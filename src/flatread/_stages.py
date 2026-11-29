"""The built-in stages: sources, formats, table finders, shapes and cleaners, each one frozen value with one job."""

import codecs
import concurrent.futures
import contextlib
import dataclasses
import io
import operator
import re
import typing
import zipfile
from collections.abc import AsyncIterable, AsyncIterator, Callable, Collection, Generator, Iterator, Mapping, Sequence

import polars as pl
import polars.selectors as cs

from flatread import _native
from flatread._columns import (
    _NUL,
    _THOUSANDS,
    _UNIT,
    Column,
    _check_above,
    _check_ending,
    _count,
    _decoded,
    _lines,
    _polars_lines,
    _polars_regex,
    _stacked,
)
from flatread._headers import _LACKED, _laid_out
from flatread._model import (
    Cells,
    Grid,
    HeaderRule,
    Lines,
    Parser,
    PdfLine,
    ReadContext,
    Records,
    Source,
    Stream,
    Table,
    TableFinder,
    _check_settings,
    _check_stage,
    _freeze,
    _FrozenMapping,
)
from flatread._reader import Reader
from flatread._zip import (
    _INFLATED_MAX,
    _LOCAL_SIGNATURE,
    _UNZIP_ERRORS,
    _files,
    _Inflating,
    _is,
    _shown,
    _Streamed,
    _unzipped,
    _whose,
)
from flatread.errors import (
    ControlTotalError,
    CorruptArchiveError,
    EmptyBodyError,
    EncodingError,
    LayoutError,
    RaggedRowError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)

if typing.TYPE_CHECKING:
    from lxml import etree

__all__ = [
    "Beside",
    "Csv",
    "Cut",
    "Derived",
    "Fixed",
    "Found",
    "Given",
    "Header",
    "Headerless",
    "Layout",
    "Long",
    "Noted",
    "Observations",
    "Padded",
    "Pdf",
    "Preamble",
    "Sdmx",
    "Sectioned",
    "Sheet",
    "Thousands",
    "Titled",
    "Trailer",
    "Transcoded",
    "Zip",
    "stream_zip",
]


#: A UTF-8 byte order mark, which polars and the field count skip.
_BOM: typing.Final = codecs.BOM_UTF8


def _numbered(height: int) -> pl.Series:
    return pl.int_range(1, height + 1, dtype=pl.Int64, eager=True).alias("number")


def _unraw(height: int) -> pl.Series:
    return pl.repeat("", height, dtype=pl.String, eager=True).alias("raw")


def _split(
    body: bytes,
    separator: str,
    quote: str | None,
    *,
    strict: bool,
    closing: typing.Literal["always", "sometimes"] | None = None,
) -> Lines:
    """Return the lines grid of *body*, UTF-8 delimited text, as ``csv.reader`` reads its lines (``_native.split_csv``).

    A quoted cell open at the body's end was cut (``TruncatedFileError``, where *strict*); any other quote out of place
    is a malformed row, and a body not UTF-8 raises ``EncodingError``. Each names the refused row by its first line. A
    separator closing a line (*closing*, :class:`Csv`'s) is dropped with its empty cell, and a line it does not close
    under ``"always"`` raises ``RaggedRowError``, naming it.
    """
    try:
        table = pl.DataFrame(_native.split_csv(body, separator, quote, strict, closing))
    except _native.SplitError as e:
        message, row, why = e.args
        if why == "unclosed":
            msg = f"line {row} {message} {separator!r}"
            raise RaggedRowError(msg, row=row) from e
        msg = f"row {row}: {message}"
        raise (TruncatedFileError if why == "cut" else ReadError)(msg, row=row) from e
    except UnicodeDecodeError as e:
        msg = f"the body is not UTF-8: {e}"
        raise EncodingError(msg) from e
    return Lines(
        cells=table.drop("width", "raw", "number"),
        widths=table["width"],
        raw=table["raw"],
        numbers=table["number"],
        separator=separator,
    )


def records_of(text: pl.DataFrame) -> Cells:
    """Return the cells grid of a format that knows its labels: *text*'s columns, every row a row, all of it text."""
    return Cells(text=text, raw=_unraw(text.height), numbers=_numbered(text.height), header=text.columns)


#: The text fastexcel gives a moment cell (a date, a time, both): what makes a cell's column loaded as times too.
_MOMENT_TEXT = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d+)?$"

# --- Sources ---


@dataclasses.dataclass(frozen=True, kw_only=True)
class Zip:
    r"""The body is a zip; the file is its one member *member* names, read as it inflates.

    *member* is the member's whole name, folders and all, as a ``str`` (``"data/x.csv"``), as ``Sheet``'s *sheet* names
    a sheet, or a compiled pattern its whole name fullmatches (``re.compile(r".*\.csv")``).

    A zip read safely refuses (a name listed twice, a member that will not inflate or that inflates past its cap)
    raises ``ReadError`` naming the member; a zip holding no such member, or several, ``UnknownLayoutError``,
    as does a zip of another count of members than *members*, where the format fixes it (``None`` takes any number).
    A folder's entry (``2026/``, as ``zip -r`` writes one) is no member. The member's name is noted on the read
    (``read.member``).

    With *bare*, a file published zipped or not: a body that is no zip, or a zip with no member matching (a workbook is
    a zip of its parts), is the file itself, read whole, whatever it holds; a zip :mod:`zipfile` opens only to fail on,
    or a body opening with a zip's first record that it cannot open (a download cut short), raises
    ``CorruptArchiveError``.

    With *every*, a table published in parts (a file a day, a file a month): every member's whole name fullmatches the
    pattern *member*, and each is read in name order as a file of its own, by the reader's format, table finder, shape
    and cells, the typed parts concatenated. A group of *member* named for a field states that field on its member's
    rows (the day a file's name writes), typed as the field, as a trailer's groups do; an unnamed group states nothing.
    A zip holding no member, or one of another name, raises ``UnknownLayoutError``, and one whose members inflate past
    the cap in all, ``ReadError``. A table of no rows is refused or taken by the reader's rule, as a whole: a part of
    no rows is an answer. A source of one's own reads a body part by part as this does: ``every`` true, ``stated`` the
    fields it states, and ``each(body)`` yielding each part's match (its name the matched string) and a context manager
    opening its stream, in order. *every* with *bare*, or with a *member* that is no pattern, raises ``LayoutError``
    when built.

    With *source*, the zip is the file *source* opens of the body, read whole, as :class:`Transcoded` reads its
    source's: a zip in a zip, ``Zip("data.csv", source=Zip("inner.zip"))``, nested as deep as the zips are. The
    member's name noted on the read is then its path through the zips holding it (``inner.zip/data.csv``), and an error
    about a zip held in another names it so (``the zip's 'inner.zip' holds 0 members named 'data.csv'``). A source read
    part by part (``every``), or *every* with a *source*, raises ``LayoutError`` when built: the zip opened is one, and
    its parts are the body's own members. So does a :class:`Transcoded` under it, at any depth, which decodes a zip's
    bytes as text: ``Transcoded(encodings, source=Zip(...))`` decodes the member.
    """

    member: str | re.Pattern[str] = dataclasses.field(kw_only=False)
    bare: bool = False
    members: int | None = None
    every: bool = False
    source: Source | None = None

    def __post_init__(self) -> None:
        _check_member(self.member, "Zip")
        if self.source is not None:
            _check_stage(self.source, "open", "source", Source)
        if getattr(self.source, "every", False):
            msg = "a Zip opens one zip, and a source read part by part opens several"
            raise LayoutError(msg)
        if any(isinstance(source, Transcoded) for source in _sources(self.source)):
            msg = (
                "a Zip reads a zip's bytes, which are no text, and a Transcoded source under it decodes them as text:"
                " Transcoded(encodings, source=Zip(...)) decodes the member"
            )
            raise LayoutError(msg)
        if self.every and self.source is not None:
            msg = "a zip read member by member is the body: every takes no source"
            raise LayoutError(msg)
        if self.members is not None and self.members < 1:
            msg = f"a zip holding its member holds one member or more, not {self.members}"
            raise LayoutError(msg)
        if self.every and self.bare:
            msg = "a zip read member by member is a zip: every takes no bare"
            raise LayoutError(msg)
        if self.every and not isinstance(self.member, re.Pattern):
            msg = f"a zip read member by member names its members by a pattern, not {self.member!r}"
            raise LayoutError(msg)

    @property
    def stated(self) -> frozenset[str]:
        """The fields *member*'s named groups state, read member by member; none, read as one member."""
        return frozenset(typing.cast("re.Pattern[str]", self.member).groupindex) if self.every else frozenset()

    @contextlib.contextmanager
    def open(self, body: bytes, read: ReadContext) -> Generator[Stream]:
        """Open the member, streaming; with *bare*, the body itself where it holds none; with *source*, its file's."""
        zipped = None  # the zip's own name, where it is a member of another: each error names it so
        if self.source is not None:
            with self.source.open(body, read) as stream:
                body = stream.read()
            zipped = read.member
        if self.bare and not self._zipped(body, zipped):
            yield io.BytesIO(body)
            return
        with _unzipped(body, self.members, zipped) as archive:
            names = _files(archive)
            found = [name for name in names if _is(self.member, name)]
            if len(found) != 1:
                msg = f"{_whose(zipped)} holds {len(found)} members {_shown(self.member)}, not one: {names[:5]!r}"
                raise UnknownLayoutError(msg)
            path = found[0] if zipped is None else f"{zipped}/{found[0]}"
            if (size := archive.getinfo(found[0]).file_size) > _INFLATED_MAX:
                msg = f"the zip's {path!r} inflates to {size} bytes, over {_INFLATED_MAX}"
                raise ReadError(msg)
            with _inflating(archive, found[0], path) as stream:
                read.member = path
                yield stream

    def each(self, body: bytes) -> Iterator[tuple[re.Match[str], contextlib.AbstractContextManager[Stream]]]:
        """Yield each member's match, in name order, and its stream's opener: one member inflating at a time."""
        with _unzipped(body, self.members) as archive:
            names = _files(archive)
            pattern = typing.cast("re.Pattern[str]", self.member)  # a pattern, as the stage checks when it is built
            matched = sorted(filter(None, map(pattern.fullmatch, names)), key=lambda match: match.string)
            if not names or len(matched) != len(names):
                msg = f"the zip holds {names[:5]!r}, not one or more members, each matching {pattern.pattern}"
                raise UnknownLayoutError(msg)
            if (size := sum(archive.getinfo(name).file_size for name in names)) > _INFLATED_MAX:
                msg = f"the zip's members inflate to {size} bytes in all, over {_INFLATED_MAX}"
                raise ReadError(msg)
            for match in matched:
                yield match, _inflating(archive, match.string, match.string)

    def _zipped(self, body: bytes, zipped: str | None) -> bool:
        """Return whether *body* is a zip holding the member *member* names.

        A body opening with a zip's first record that zipfile cannot open was cut or damaged: it raises, as a zip, named
        *zipped* where it is a member of another zip.
        """
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                return any(_is(self.member, name) for name in _files(archive))
        except zipfile.BadZipFile as e:
            if not body.startswith(_LOCAL_SIGNATURE):
                return False
            msg = f"{_whose(zipped, 'the body')} is a zip that will not open: {e}"
            raise CorruptArchiveError(msg) from e
        except _UNZIP_ERRORS as e:
            msg = f"{_whose(zipped, 'the body')} is a zip that will not open: {e}"
            raise CorruptArchiveError(msg) from e


@contextlib.contextmanager
def _inflating(archive: zipfile.ZipFile, name: str, path: str) -> Generator[Stream]:
    """Open the zip's member *name*, its reads raising ``ReadError`` as it inflates (a cut stream, a CRC that fails).

    Each error names the member by *path*: its name, or its path through the zips holding it.
    """
    try:
        member = archive.open(name)
    except _UNZIP_ERRORS as e:  # a damaged header, an encrypted member, a method zipfile lacks
        msg = f"the zip's {path!r} will not inflate: {e}"
        raise CorruptArchiveError(msg) from e
    with member:
        yield _Inflating(path, member)


def stream_zip(
    chunks: AsyncIterable[bytes], *, member: str | re.Pattern[str], alone: bool = False, nested: bool = False
) -> AsyncIterator[bytes]:
    r"""Yield one member of a zip arriving as *chunks* (an async download), its bytes as they inflate, then check it.

    For a zip too large to hold whole (FINRA's monthly short sales, SEC's market structure archives), beside the
    reader, which takes a whole body, as its finders need the whole table. The zip is read forward by its local headers
    and the member's bytes are yielded as they arrive, a MiB at most a step however much a chunk holds or inflates to,
    neither the zip nor the member held: a caller joins them for a reader of the member alone
    (``reader.frame(b"".join([b async for b in stream_zip(...)]))``) or cuts them into blocks of whole lines and reads
    each. The member is the first whose whole name, folders and all, is *member*, a ``str`` (``"data/x.csv"``), or
    fullmatches it, a compiled pattern (``(?:.*/)?x\.csv``), stored or deflated, zip64 or not; a folder's own entry
    (``dir/``) is none. Its name and sizes are read as :mod:`zipfile` reads them: the name by Info-ZIP's Unicode Path
    record, and to a NUL; a zip64 record's size only where its header's is ``0xFFFFFFFF``; a deflated member of no data
    as empty; and one whose header states its sizes beside a descriptor's flag, by them, where no descriptor follows.
    Each member before it is passed as it arrives, by the size its header states, or, one whose data descriptor alone
    states it, inflated to its end and dropped, its data's size alone checked: damage within data no one reads does not
    matter. The read stops at the member's end, once the signature of the record after it has arrived, so the rest of
    the zip is never fetched, nor a later member matching seen (``Zip``, which reads the zip's directory, refuses two).
    The member's CRC-32 and size are checked once it ends, so a damaged member may raise after its bytes (one inflating
    past the size its header states raises at once): what was yielded is the file only once the loop ends without
    raising.

    A member is followed by the next member's local header or the central directory: the read takes a member's header
    at its word where one of those follows the member. Damage that leaves a header consistent goes unseen, as where a
    stored member's CRC-32 and sizes are all zeroed and its data is itself a zip, whose first record then passes for
    the next member's (*alone*, under which the central directory follows the member, refuses that where the data
    opens with a local header, as it refuses a later member matching); and a deflated member's data ends where its
    stream does when one of those follows the stream short of the size its header states (bytes up to that size are
    otherwise passed, as :mod:`zipfile` passes them). A zip set before another one, in one body, is read as the zip:
    :mod:`zipfile` reads the last, by its directory, which a forward read never reaches. A mark a zip written to be
    split opens with is passed; a stub before it (a self-extracting zip's) is no zip. With *nested*, each zip stored in
    the zip (a ``.zip`` member, stored, not encrypted, that opens with a local header) is read in its place, its
    members looked through as the zip's own, then the rest of it read to check its own CRC-32 and size (SEC's
    by-exchange archives, the month's file in the zip or in a zip in it); a zip stored in one of those raises. With
    both, no member follows the member in the zip holding it, nor the stored zip holding it in the zip.

    A body that is no zip raises ``CorruptArchiveError``, as does a member that will not inflate, does not match its
    CRC-32 and size or its descriptor's sizes, states sizes in a zip64 record it lacks, is stored with two sizes, or is
    followed by no record of the zip's: the sizes its header states are not its own, or a writer set a block of its own
    there (an APK's signing block, before its directory). A zip cut short (a download stopped) raises
    ``TruncatedFileError``, and a zip stored in the zip cut short, ``CorruptArchiveError``; a zip of no member matching
    (an empty one too), or of a member after it under *alone*, ``UnknownLayoutError``. ``ReadError`` is raised for a
    member that cannot be read forward: the member encrypted or compressed by a method other than storing and
    deflating, as is one before it whose size only its descriptor states, which must be read to be passed; and any
    stored with its size in its descriptor alone, after its data (as :mod:`zipfile` streams one), whose end a forward
    read cannot find, an empty one too, as its data could open as an empty member's descriptor would. A name that is
    not the UTF-8 its flag states, or whose Unicode Path record is no UTF-8, raises ``EncodingError``. Each names the
    member, as ``ReadError.member``, where it is one member's. A member whose descriptor alone states its size is read
    as long as its download goes on, so a download that never ends is to be bounded where it is fetched (a timeout, a
    size). A *member* that is neither a ``str`` nor a compiled pattern of ``str`` raises ``LayoutError`` at the call,
    before a chunk is read.
    """
    _check_member(member, "stream_zip")
    return _Streamed(member, alone=alone, nested=nested).inflated(chunks)


def _sources(source: Source | None) -> Iterator[Source]:
    """Yield *source* and each source it opens the body through, outermost first (a ``Zip``'s own *source*)."""
    while source is not None:
        yield source
        source = source.source if isinstance(source, (Zip, Transcoded)) else None


def _check_member(member: object, what: str) -> None:
    """Refuse a *member* that is neither a name (a ``str``) nor a compiled pattern of ``str``: what names a member."""
    if not isinstance(member, str) and not (isinstance(member, re.Pattern) and isinstance(member.pattern, str)):
        msg = f"{what} reads the member a str names, or one a compiled pattern of str fullmatches, not {member!r}"
        raise LayoutError(msg)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Transcoded:
    """A file written in a legacy encoding (EIA's Windows-1252), read as UTF-8 by the format.

    The file is the body, or what *source* opens of it (a zip's member); it is decoded by the first of *encodings*
    that reads it (``utf-16`` only where it opens with its byte-order mark), after dropping *eof*, a byte it ends with
    after its last line (DOS's end-of-file mark). One none decodes raises ``EncodingError``, unless *lossy*: then a
    byte the last does not decode is U+FFFD. Raises ``LayoutError``, when built, for no encodings or one Python lacks.
    A format that decodes its own bytes (``Xml``, ``XmlRecords``, ``Sdmx``, ``Html``, ``HtmlRecords``, ``Sheet``,
    ``Pdf``, a ``Derived`` over one) reads them in the encoding its file declares, not the UTF-8 this hands it: a reader
    of one with this anywhere in its source chain raises ``LayoutError`` when built, as does a :class:`Zip` over it.
    """

    encodings: Sequence[str] = dataclasses.field(kw_only=False)
    eof: bytes = b""
    lossy: bool = False
    source: Source | None = None

    def __post_init__(self) -> None:
        _freeze(self)
        if self.source is not None:
            _check_stage(self.source, "open", "source", Source)
        if getattr(self.source, "every", False):
            msg = "Transcoded decodes one stream, and a source read part by part opens several"
            raise LayoutError(msg)
        if isinstance(self.encodings, (str, bytes)) or not self.encodings:
            msg = f"Transcoded names {self.encodings!r}, not the codecs its body may be written in"
            raise LayoutError(msg)
        for encoding in self.encodings:
            try:
                codecs.lookup(encoding)
            except LookupError as e:
                msg = f"Transcoded's encoding {encoding!r} is no codec Python reads"
                raise LayoutError(msg) from e

    @contextlib.contextmanager
    def open(self, body: bytes, read: ReadContext) -> Generator[Stream]:
        """Open the file as UTF-8."""
        if self.source is None:
            yield io.BytesIO(self._utf8(body))
            return
        with self.source.open(body, read) as stream:
            data = stream.read()
        yield io.BytesIO(self._utf8(data))

    def _utf8(self, data: bytes) -> bytes:
        return _decoded(data.removesuffix(self.eof), self.encodings, lossy=self.lossy).encode()


# --- Formats ---


@dataclasses.dataclass(frozen=True, kw_only=True)
class Csv:
    """A delimited file: rows of cells split at *separator*, a cell quoted with *quote* (``None``: nothing is quoted).

    *final_line_ending* is whether the file always ends its last line with a line ending, so a body that ends otherwise
    was cut; ``None`` leaves it unchecked. *misquoted* reads a quote that does not close its cell as text, and a cell
    left open at the end runs to it (``csv``'s ``strict`` off), for a file whose prose notes misquote (``"ts."
    Holdings o"``); a cell quoted cleanly still holds its separator. Raises ``LayoutError`` when built for a separator
    or quote that is not one character, ends a line, or is the other, and for *misquoted* where nothing is quoted.

    *blank_rows* is what a blank line inside the table is (an empty one, which ``csv`` reads as no cells: a one-column
    file's line of spaces is that text), as ``Sheet``'s is of an empty row, under every finder that reads a table's
    rows to its end (:class:`Header`, :class:`Preamble`, :class:`Titled`, :class:`Headerless`, and :class:`Given`,
    :class:`Sectioned` or :class:`Trailer` over one): ``"refuse"``, raised, naming its line; ``"drop"``, no row;
    ``"keep"``, a row of no values. A :class:`Report` reads its lines by it, a blank one of whitespace alone, as a
    printed report's is. A :class:`Noted` table ends at one, and a :class:`Cut` and a :class:`Found` drop theirs, so
    each refuses another rule than ``"refuse"`` when the reader is built.

    *closing* is a separator closing a line, past its last cell: ``"always"``, every line's, the header's too (a line
    without it raises ``RaggedRowError``, naming it, and so does a quoted cell spanning lines, whose first line ends
    inside it); ``"sometimes"``, a line's that may write one (a separator just before a line ending is dropped, with
    the empty cell after it, so a row whose real last cell is empty is one short and raises). A separator inside a
    quoted cell is the cell's, whatever ends its line.

    A CSV writes each cell exactly (:attr:`exact`): a number padded with whitespace (`` 5``) is refused and a text
    cell of spaces is that text, unless a :class:`Padded` cleaner strips them. One byte order mark opens the body or
    none; a second raises ``EncodingError``.
    """

    #: The engine reads its cells as written: no number trimmed, no text of spaces taken for no value.
    exact: typing.ClassVar[bool] = True

    separator: str = ","
    quote: str | None = '"'
    final_line_ending: bool | None = None
    misquoted: bool = False
    closing: typing.Literal["always", "sometimes"] | None = None
    blank_rows: typing.Literal["refuse", "drop", "keep"] = "refuse"

    def __post_init__(self) -> None:
        for what, character in (("separator", self.separator), ("quote", self.quote)):
            if character is not None and (len(character) != 1 or character in "\r\n"):
                msg = f"the Csv {what} is {character!r}, not one character that ends no line"
                raise LayoutError(msg)
        if self.separator == self.quote:
            msg = f"the Csv separator {self.separator!r} is its quote too, which tells no cell's end"
            raise LayoutError(msg)
        if self.quote is None and self.misquoted:
            msg = "a Csv that quotes nothing (quote=None) misquotes no cell: misquoted takes a quote"
            raise LayoutError(msg)

    def grid(self, stream: Stream, read: ReadContext) -> Lines:
        """Return the file's rows of cells: each line's (a quoted cell may span lines), its raw text and line number.

        The rows are ``csv.reader``'s, of the body's lines split at LF (a lone CR is a cell's text), split natively, a
        separator closing a line dropped as each row is split (*closing*).
        """
        del read
        grid = _split(
            self._checked(stream.read()), self.separator, self.quote, strict=not self.misquoted, closing=self.closing
        )
        return dataclasses.replace(grid, blank_rows=self.blank_rows)

    def _checked(self, body: bytes) -> bytes:
        """Return *body* less its byte order mark, or raise for a body empty, cut or opening with two marks.

        *final_line_ending* says whether it is cut. :func:`_split` refuses a body not UTF-8, as it reads it.

        A blank line where the header stands is the table finder's to refuse: a preamble may open with one.
        """
        if not body or body.isspace():
            msg = "the body is empty"
            raise EmptyBodyError(msg)
        if self.final_line_ending is not None:
            _check_ending(body, final_line_ending=self.final_line_ending)
        body = body.removeprefix(_BOM)
        # polars' parser drops a byte order mark too: a second would leave the first label's text unread.
        if body.startswith(_BOM):
            msg = "the body opens with two byte order marks: the second, U+FEFF, is the first cell's text"
            raise EncodingError(msg)
        return body


@dataclasses.dataclass(frozen=True, kw_only=True)
class Fixed:
    """A fixed-width text table: each line's cells at the places its row struct's ``Span`` fields lay out.

    Each field the table finder does not state names a :class:`~flatread.fields.Span`, its cell's characters *start*
    up to *end*, as Python slices count; the spans are in order, none empty or overlapping, and a stated field (a
    trailer's group) takes none. Columns may touch (``000000006000000000``), so their places are the struct's, not
    found in a header: a header, where the file writes one, is the labels, each in its column's place (the table
    finder's to check, as for any format; :class:`Headerless` for none). A line laid out so is as long as the last
    span's end with only spaces between its columns, and its row is each span's text stripped of its spaces. Any other
    line (a title, a trailer, a line cut short) is a row of no cells, which no laid-out row is, beside its text: a
    finder reads it by that text, and refuses it as the header or a row of the table with ``RaggedRowError``, naming
    it. Inside the table, a blank line (one of no text) is as *blank_rows* says, as for :class:`Csv`: ``"refuse"``
    raises ``ReadError``, naming its line; ``"drop"`` reads no row; ``"keep"``, a row of no values.
    *final_line_ending* is :class:`Csv`'s. Raises ``EmptyBodyError`` for an empty body, ``EncodingError`` for one not
    UTF-8, and ``LayoutError`` when the reader is built for a field out of its place, spans that are not in order, or a
    :class:`Headerless` finder whose *fields* are not the spanned ones in the struct's order, as the spans lay the
    cells out (one a ``Given``, ``Sectioned`` or ``Trailer`` hands the grid to, too).

    It reads each cell exactly (:attr:`exact`), as :class:`Csv` does: it strips the spaces that pad a cell, so a cell
    of spaces is no value, and what whitespace remains (a tab) is the file's text, which a number is refused for.
    """

    #: The engine reads its cells as written: the spaces are stripped here, and nothing else is trimmed.
    exact: typing.ClassVar[bool] = True

    final_line_ending: bool | None = None
    blank_rows: typing.Literal["refuse", "drop", "keep"] = "refuse"

    def check(self, columns: Sequence[Column], table: TableFinder) -> None:
        """Raise ``LayoutError`` unless each of *columns* but *table*'s stated ones names a span, in order."""
        for column in columns:
            if (column.span is None) != (column.field in table.stated):
                msg = f"the field {column.field!r} needs a Span, its column's place, and a stated field takes none"
                raise LayoutError(msg)
        spans = [column.span for column in columns if column.span is not None]
        ends = [0, *(span.end for span in spans)]
        if not spans or any(
            span.start < end or span.end <= span.start for span, end in zip(spans, ends[:-1], strict=True)
        ):
            msg = f"the spans {spans} are not one or more, in order, each after the last, none empty"
            raise LayoutError(msg)
        spanned = [column.field for column in columns if column.span is not None]
        headerless = next((finder for finder in _finders(table) if isinstance(finder, Headerless)), None)
        fields = None if headerless is None or headerless.fields is None else list(headerless.fields)
        if fields is not None and fields != spanned:
            msg = f"the Headerless fields {fields} are not the spanned fields {spanned}, as the spans lie"
            raise LayoutError(msg)

    def grid(self, stream: Stream, read: ReadContext) -> Lines:
        """Return the file's rows: each line's cells at the spans, or the line as one cell where it is not laid out."""
        body = stream.read()
        if not body or body.isspace():
            msg = "the body is empty"
            raise EmptyBodyError(msg)
        if self.final_line_ending is not None:
            _check_ending(body, final_line_ending=self.final_line_ending)
        spans = [(column.span.start, column.span.end) for column in read.columns.values() if column.span is not None]
        frame = _lines(body).to_frame("line")
        # A line not laid out holds no cells: no laid-out row's width (0), whatever the spans' count.
        cells = pl.DataFrame(_native.split_fixed(frame, spans))
        return Lines(
            cells=cells.drop("width"),
            widths=cells["width"],
            raw=frame["line"],
            numbers=_numbered(frame.height),
            blank_rows=self.blank_rows,
        )


@dataclasses.dataclass(frozen=True, kw_only=True)
class Sheet:
    """A workbook's sheet, each cell of the kind the workbook stored, beside its text.

    *sheet* names it: its name, its place in the workbook (``0`` the first), the one sheet whose
    whole name fullmatches a pattern, or ``None``, the workbook's one sheet whatever its name. A
    workbook without it (no sheet of the name, none or several matching, too few sheets for the place) raises
    ``UnknownLayoutError``; a place below 0 raises ``LayoutError`` when built.

    With *every*, a table published a sheet a part (a sheet a year): every sheet's
    whole name fullmatches the pattern *sheet*, and each is read in workbook order as a file of its own, by the
    reader's table finder, shape and cells, the typed parts concatenated, as :class:`Zip`'s *every* reads a zip's
    members. A group of *sheet* named for a field states that field on its sheet's rows (the year a name writes), and
    an error inside a sheet names it (``ReadError.member``). A workbook of no sheet, or of one of another name, raises
    ``UnknownLayoutError``; a part of no rows is an answer, and the reader's rule takes or refuses a table of none, as
    a whole. *every* with a sheet that is no pattern raises ``LayoutError`` when built.

    Its grid is a rectangle of the sheet's cells from row 1, each row numbered as Excel numbers it: a cell is text, a
    number (its text every digit it holds), a boolean, or a moment (a date or time cell), and an empty cell, or one of
    only spaces, is none. Each row's raw text is its cells joined by tabs up to its last filled one, what a
    :class:`Titled` title matches. *blank_rows* is what an empty row inside the table is, under every finder that
    reads a table's rows to its end (:class:`Header`, :class:`Preamble`, :class:`Titled`, :class:`Headerless`,
    and :class:`Beside`, :class:`Given` or :class:`Trailer` over one): ``"refuse"``, raised;
    ``"drop"``, a gap no row stands for (Cboe's VXO archive, between two days); ``"keep"``, a row of no values (a table
    whose rows keep their places, CFTC's Swaps Report). Each row keeps its number,
    so an error and a ``Numbered(of="file")`` field name the sheet's own row. A :class:`Noted` table ends at an empty
    row, and a :class:`Cut` and a :class:`Found` drop theirs, so each refuses another rule than ``"refuse"`` when the
    reader is built.

    fastexcel reads the workbook, but for a BIFF3 or BIFF4 one (Excel 3 and 4), known by the record it opens with,
    which calamine cannot open: xlrd reads it, each cell of the kind xlrd reads and its
    text as fastexcel would write it (an error cell its code, ``#N/A``, as text). One xlrd cannot read raises
    ``ReadError``.
    """

    #: A sheet stores date cells, so a date-and-time or time field may name no ``Format``: it reads them alone.
    moments: typing.ClassVar[bool] = True
    #: A workbook is a zip of parts, each in the encoding it declares: its reader takes no ``Transcoded`` source.
    decodes: typing.ClassVar[bool] = True
    sheet: str | int | re.Pattern[str] | None = None
    #: Whether the sheet writes numbers as text too (``' 1.03'`` beside ``0.60``): a number field's text cell is then
    #: read as its text's number, strictly (with ``cells=[Padded()]``, a number padded with spaces too).
    text_numbers: bool = False
    blank_rows: typing.Literal["refuse", "drop", "keep"] = "refuse"
    every: bool = False
    #: The workbook a read sheet by sheet opened once (:meth:`each`), which each of its sheets' parts reads from, and
    #: the body it opened it from: a part handed any other body opens that one, bounded, as a sheet of its own does.
    _book: typing.Any = dataclasses.field(default=None, init=False, repr=False, compare=False)
    _from: bytes | None = dataclasses.field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.blank_rows not in ("refuse", "drop", "keep"):
            msg = f"a sheet's blank row is refused, dropped or kept, not {self.blank_rows!r}"
            raise LayoutError(msg)
        if isinstance(self.sheet, bool) or (isinstance(self.sheet, int) and self.sheet < 0):
            msg = f"a sheet's place in its workbook counts from 0, not {self.sheet!r}"
            raise LayoutError(msg)
        if self.every and not isinstance(self.sheet, re.Pattern):
            msg = f"a workbook read sheet by sheet names its sheets by a pattern, not {self.sheet!r}"
            raise LayoutError(msg)

    @property
    def stated(self) -> frozenset[str]:
        """The fields *sheet*'s named groups state, read sheet by sheet; none, read as one sheet."""
        return frozenset(typing.cast("re.Pattern[str]", self.sheet).groupindex) if self.every else frozenset()

    def each(self, body: bytes) -> Iterator[tuple[re.Match[str], Sheet]]:
        """Yield each sheet's match, in workbook order, and the format reading that sheet alone."""
        from flatread._excel import _biff_book, _workbook  # noqa: PLC0415 (the excel extra)

        pattern = typing.cast("re.Pattern[str]", self.sheet)
        if _biff(body):
            book = _biff_book(body)
            names = typing.cast("list[str]", book.sheet_names())  # xlrd's Book, which xlrd does not type
        else:
            book = _workbook(body)
            names = book.sheet_names
        matched = [match for match in map(pattern.fullmatch, names) if match is not None]
        if not names or len(matched) != len(names):
            msg = f"the workbook holds the sheets {names[:5]!r}, not one or more, each matching {pattern.pattern!r}"
            raise UnknownLayoutError(msg)
        for match in matched:
            part = dataclasses.replace(self, sheet=match.string, every=False)
            object.__setattr__(part, "_book", book)  # opened once, each sheet bounded as it is read
            object.__setattr__(part, "_from", body)
            yield match, part

    def _shared(self, body: bytes) -> typing.Any:  # noqa: ANN401 (fastexcel's workbook, or xlrd's)
        """Return the workbook :meth:`each` opened for this part, where *body* is the one it opened; else ``None``."""
        return self._book if self._book is not None and (body is self._from or body == self._from) else None

    def _name(self, names: Sequence[str]) -> str:
        """Return the name of the sheet read, of the workbook's sheets *names* in order, or raise for none."""
        match self.sheet:
            case None:
                found, what = list(names), "one"
            case str():
                found, what = [name for name in names if name == self.sheet], repr(self.sheet)
            case int():
                found, what = list(names[self.sheet : self.sheet + 1]), f"a sheet {self.sheet} (from 0)"
            case _:
                found = [name for name in names if self.sheet.fullmatch(name)]
                what = f"one matching {self.sheet.pattern!r}"
        if len(found) != 1:
            msg = f"the workbook holds the sheets {list(names)!r}, not {what}"
            raise UnknownLayoutError(msg)
        return found[0]

    def typed(self, body: bytes, dtypes: Mapping[str, type[pl.DataType]], null_values: Sequence[str]) -> Table | None:  # noqa: PLR0911 (a None for each doubt)
        """Return the table of a sheet that is its header of *dtypes*' labels and full rows, read typed in one load.

        fastexcel's strict load types each column by every one of its cells and refuses a column mixing kinds, so a
        column it loads as its field's kind (``Float64`` a number's, ``Boolean`` a boolean's, ``String`` a text's)
        holds cells of that kind alone, as :meth:`grid`'s kinds would find. ``None`` where the sheet may be anything
        else: another header, a cell right of it, a column of another kind or of mixed kinds, a number not whole in an
        integer's column (or past 64 bits), a NaN (the load's reading of a text cell ``nan``), any empty cell (a cell
        the load reads as none though it may hold an error or a word for none), or a row the grid finds empty (each of
        its cells empty text or spaces); :meth:`grid`'s reading then reads it, and names what is wrong. So is a read
        with *null_values*: a sheet that writes a word for none writes it among numbers, which the load refuses, so it
        is the grid's to read from the start. The sheet is bounded first, as every load of it is; its text columns are
        left to the engine, which blanks them.
        """
        if null_values or _biff(body):  # a word for none mixes kinds where written; xlrd's grid reads a BIFF3 or 4
            return None
        from flatread._excel import _BoundedXlsx, _failed, _loading, _workbook  # noqa: PLC0415
        from flatread._excel import _whole as _whole_numbers  # noqa: PLC0415 (Csv's own _whole is another)

        workbook = _workbook(body) if (shared := self._shared(body)) is None else shared
        name = self._name(workbook.sheet_names)
        if isinstance(workbook, _BoundedXlsx):
            with _loading(f"the workbook's {name!r} sheet will not load"):
                workbook.bound(name)
        try:
            # skip_rows=0: fastexcel skips a sheet's leading empty rows by default, which the grid reads as rows 1, 2...
            frame = workbook.load_sheet(
                name, header_row=0, skip_rows=0, dtype_coercion="strict", schema_sample_rows=None
            ).to_polars()
        except BaseException as e:  # a mixed column, or a cell calamine panics on typed: the grid's loads read it
            if not _failed(e):
                raise
            return None
        if frame.columns != list(dtypes) or frame.null_count().sum_horizontal().item():
            return None
        typed = []
        for label, dtype in dtypes.items():
            column = frame[label]
            if dtype == pl.Int64 and column.dtype == pl.Float64:
                if not _whole_numbers(column).all():
                    return None
                column = column.cast(pl.Int64)
            if column.dtype != dtype:  # a column of another kind than its field's: the grid's to refuse or read
                return None
            if dtype == pl.Float64 and column.is_nan().any():  # the load reads a text nan so: the grid's to tell
                return None
            typed.append(column)
        # A row of text cells each of spaces alone, or empty text, is a row the grid finds empty (and refuses).
        if all(dtype == pl.String for dtype in dtypes.values()) and (
            frame.select(pl.all_horizontal(pl.all().str.strip_chars() == "").any()).item()
        ):
            return None
        return Table(pl.DataFrame(typed), pl.int_range(2, frame.height + 2, eager=True).alias("number"))

    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the sheet's cells and their kinds, the sheet loaded three times, a column holding a moment four.

        Each ``Cell`` field's cell is noted on *read*, from the whole sheet, before any finder cuts it: a cell outside
        the sheet is an empty one.
        """
        import fastexcel  # noqa: PLC0415 (the excel extra)

        from flatread._excel import _BoundedXlsx, _loading, _refuse_day_60, _workbook  # noqa: PLC0415

        body = stream.read()
        if _biff(body):
            return self._biff_grid(body, read)
        workbook = _workbook(body) if (shared := self._shared(body)) is None else shared
        name = self._name(workbook.sheet_names)
        if isinstance(workbook, _BoundedXlsx):  # bounded once, before any load: the others open it unbounded
            with _loading(f"the workbook's {name!r} sheet will not load"):
                workbook.bound(name)

        def load(kind: typing.Literal["float", "boolean"]) -> pl.DataFrame:
            """Load the sheet as *kind* in a workbook of its own: one workbook loads one sheet at a time."""
            with _loading(f"the workbook's {name!r} sheet will not load"):
                opened = fastexcel.read_excel(body)
                return opened.load_sheet(name, header_row=None, skip_rows=0, dtypes=kind).to_polars()

        # The three loads at once, each its own parse of the sheet: a load holds no lock of Python's.
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            loading = [pool.submit(load, kind) for kind in ("float", "boolean")]
            with _loading(f"the workbook's {name!r} sheet will not load"):
                sheet = workbook.load_sheet(name, header_row=None, skip_rows=0, dtypes="string")
                places = [column.absolute_index for column in sheet.available_columns()]
                text = sheet.to_polars()
            floats, bools = (future.result() for future in loading)
        if not text.width:
            return _stating(Cells(text=text, raw=_unraw(text.height), numbers=_numbered(text.height)), places, read)
        names = [str(at) for at in range(text.width)]
        for kind, frame in (("text", text), ("float", floats), ("boolean", bools)):
            if frame.shape != (text.height, len(places)):
                msg = f"the {name!r} sheet's {kind} load is {frame.shape}, not {(text.height, len(places))}"
                raise ReadError(msg)
            frame.columns = names
        floats = floats.cast(pl.Float64, strict=False)
        # A number's text with every digit it holds (fastexcel's text rounds it), and a cell of spaces none.
        text = pl.concat([text, floats.rename(lambda c: f"{c}:f")], how="horizontal").select(
            pl.when(pl.col(f"{c}:f").is_not_null() & (pl.col(c).cast(pl.Float64, strict=False) != pl.col(f"{c}:f")))
            .then(pl.col(f"{c}:f").cast(pl.String))
            .otherwise(pl.col(c))
            .alias(c)
            for c in names
        )
        text = text.with_columns(pl.when(pl.all().str.strip_chars() != "").then(pl.all()).name.keep())
        # A cell's kind, from its loads: a number loads as a float and a boolean, a boolean as both too but its text
        # is ``true`` or ``false``, a text loads as neither (a numeral as a float alone). A moment loads as neither
        # and its text is a time: only a column holding such a cell is loaded a fourth time, as times, to tell a
        # moment from a text written like one (and so a column of numbers alone is never loaded as times, which
        # panics on a number such as -1e300, far outside the years a time holds).
        both = pl.concat([text, floats.rename(lambda c: f"{c}:f"), bools.rename(lambda c: f"{c}:b")], how="horizontal")
        kinds = both.select(
            pl.when(pl.col(c).is_null())
            .then(None)
            .when(pl.col(f"{c}:b").is_not_null() & pl.col(c).is_in(["true", "false"]))
            .then(pl.lit("bool"))
            .when(pl.col(f"{c}:b").is_not_null() & pl.col(f"{c}:f").is_not_null())
            .then(pl.lit("number"))
            .when(pl.col(f"{c}:b").is_null() & pl.col(f"{c}:f").is_null() & pl.col(c).str.contains(_MOMENT_TEXT))
            .then(pl.lit("maybe"))
            .otherwise(pl.lit("text"))
            .alias(c)
            for c in names
        )
        moments = pl.DataFrame({c: pl.Series(c, [None] * text.height, pl.Datetime("us")) for c in names})
        if timed := [c for c in names if (kinds[c] == "maybe").any()]:
            with _loading(f"the workbook's {name!r} sheet will not load its times"):
                loaded = workbook.load_sheet(
                    name,
                    header_row=None,
                    skip_rows=0,
                    use_columns=[places[int(c)] for c in timed],
                    dtypes={places[int(c)]: "datetime" for c in timed},
                ).to_polars()
            if loaded.shape != (text.height, len(timed)):
                msg = f"the {name!r} sheet's datetime load is {loaded.shape}, not {(text.height, len(timed))}"
                raise ReadError(msg)
            loaded.columns = timed
            moments = moments.with_columns(loaded.cast(pl.Datetime("us"), strict=False))
            kinds = kinds.with_columns(
                pl.when(pl.col(c) == "maybe")
                .then(pl.when(moments[c].is_not_null()).then(pl.lit("moment")).otherwise(pl.lit("text")))
                .otherwise(pl.col(c))
                .alias(c)
                for c in timed
            )
            _refuse_day_60(workbook, name, {c: places[int(c)] for c in timed}, kinds=kinds, moments=moments)
        raw = text.select(pl.concat_str(pl.all().fill_null(""), separator="\t").str.strip_chars_end("\t")).to_series()
        cells = Cells(
            text=text,
            raw=raw.alias("raw"),
            numbers=_numbered(text.height),
            kinds=kinds,
            floats=floats,
            moments=moments,
            blank_rows=self.blank_rows,
        )
        return _stating(cells, places, read)

    def _biff_grid(self, body: bytes, read: ReadContext) -> Cells:
        """Return a BIFF3 or BIFF4 sheet's cells and their kinds, read by xlrd, from its first filled column."""
        import xlrd  # noqa: PLC0415 (the excel extra)

        from flatread._excel import _biff_book, _biff_text  # noqa: PLC0415

        book = _biff_book(body) if (shared := self._shared(body)) is None else shared
        sheet = book.sheet_by_name(self._name(book.sheet_names()))
        empty = {xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK}
        first = next((at for at in range(sheet.ncols) if set(sheet.col_types(at)) - empty), sheet.ncols)
        places = list(range(first, sheet.ncols))
        kinds_of = {xlrd.XL_CELL_NUMBER: "number", xlrd.XL_CELL_DATE: "moment", xlrd.XL_CELL_BOOLEAN: "bool"}
        frames: list[dict[str, list[typing.Any]]] = [{}, {}, {}, {}]
        for name, at in enumerate(places):
            text, kinds, floats, moments = (frame.setdefault(str(name), []) for frame in frames)
            for row, (kind, value) in enumerate(zip(sheet.col_types(at), sheet.col_values(at), strict=True)):
                cell = _biff_text(book.datemode, kind, value, row, at)
                held = cell is not None and cell.strip() != ""
                text.append(cell if held else None)
                kinds.append(kinds_of.get(kind, "text") if held else None)
                floats.append(value if held and kind == xlrd.XL_CELL_NUMBER else None)
                moments.append(
                    xlrd.xldate_as_datetime(value, book.datemode) if held and kind == xlrd.XL_CELL_DATE else None
                )
        text, kinds, floats, moments = (
            pl.DataFrame(frame, schema=dict.fromkeys(frame, dtype))
            for frame, dtype in zip(frames, (pl.String, pl.String, pl.Float64, pl.Datetime("us")), strict=True)
        )
        if not text.width:
            return _stating(Cells(text=text, raw=_unraw(sheet.nrows), numbers=_numbered(sheet.nrows)), places, read)
        raw = text.select(pl.concat_str(pl.all().fill_null(""), separator="\t").str.strip_chars_end("\t")).to_series()
        cells = Cells(
            text, raw.alias("raw"), _numbered(text.height), kinds, floats, moments, blank_rows=self.blank_rows
        )
        return _stating(cells, places, read)


def _biff(body: bytes) -> bool:
    """Return whether *body* is a BIFF3 or BIFF4 workbook, by the record it opens with: what calamine cannot open."""
    from flatread._excel import _BIFF_BOFS  # noqa: PLC0415 (the excel extra's module)

    return int.from_bytes(body[:2], "little") in _BIFF_BOFS


def _stating(grid: Cells, places: Sequence[int], read: ReadContext) -> Cells:
    """Return a sheet's *grid*, each ``Cell`` field's cell in it noted on *read*: its text, and its kind kept.

    *places* are the grid's columns' places on the sheet (``A`` is 0); a cell past its rows or columns is empty.
    """
    for column in read.columns.values():
        if column.cell is None:
            continue
        row, at = column.cell
        name = str(places.index(at)) if at in places and row <= grid.height else None
        one = [
            pl.Series(column.label, [None], dtype)
            if name is None or frame is None
            else frame[name].slice(row - 1, 1).alias(column.label)
            for frame, dtype in zip((grid.text, grid.kinds, grid.floats, grid.moments), _LACKED, strict=True)
        ]
        read.stated[column.field] = one[0][0]
        read.stated_at[column.field] = row  # its cell's row, which an error of its value names
        text, kinds, floats, moments = (series.to_frame() for series in one)
        read.cells[column.field] = Table(text, pl.Series("number", [row]), kinds, floats, moments)
    return grid


@dataclasses.dataclass(frozen=True, kw_only=True)
class Layout:
    """How a PDF lays its table out, in points, and the three steps that read one by its columns' places.

    Each page's lines are sorted top to bottom, then left to right, and segments on one baseline (tops less than
    *baseline* apart) are one line. :meth:`edges` finds each column's left edge on its header line, :meth:`runs` splits
    lines into rows (no more than *row_gap* apart), and :meth:`cells` gives each column its characters, a character
    belonging to a column though it sits up to *slack* left of its edge.
    """

    row_gap: float = dataclasses.field(kw_only=False)
    slack: float = 0.0
    baseline: float = 1.0

    def lines(self, lines: Sequence[PdfLine]) -> list[PdfLine]:
        """Return *lines* (:func:`~flatread._pdf.text_layer`'s) as the pages lay them out."""
        from flatread._pdf import _joined  # noqa: PLC0415 (the pdf extra loads only when a PDF is read)

        drawn = sorted(
            (line for line in lines if line.text.strip()), key=lambda line: (line.page, -line.top, line.chars[0][0])
        )
        merged: list[list[PdfLine]] = []
        for line in drawn:
            if merged and merged[-1][0].page == line.page and merged[-1][0].top - line.top < self.baseline:
                merged[-1].append(line)
            else:
                merged.append([line])
        return [_joined(segments) for segments in merged]

    def edges(self, line: PdfLine, labels: Sequence[str]) -> list[float] | None:
        """Return each column's left edge, where its label's first word starts on *line* (``None``: one is not)."""
        edges: list[float] = []
        at = 0
        for label in labels:
            found = re.compile(rf"(?<!\S){re.escape(label.split()[0])}(?!\S)", re.IGNORECASE).search(line.text, at)
            if found is None:
                return None
            edges.append(line.chars[found.start()][0])
            at = found.end()
        return edges

    def cells(self, lines: Sequence[PdfLine], edges: Sequence[float]) -> list[str]:
        """Return each column's cell: every character at or right of its edge, less *slack*, its lines joined."""
        cells: list[list[str]] = [[] for _ in edges]
        for line in lines:
            parts: list[list[str]] = [[] for _ in edges]
            for x, c in line.chars:
                parts[max((i for i, edge in enumerate(edges) if edge <= x + self.slack), default=0)].append(c)
            for cell, part in zip(cells, parts, strict=True):
                if "".join(part).strip():
                    cell.append("".join(part))
        return [" ".join(" ".join(cell).split()) for cell in cells]

    def runs(self, lines: Sequence[PdfLine]) -> list[list[PdfLine]]:
        """Split *lines* into rows: runs no more than *row_gap* points apart, a page break ending one."""
        runs: list[list[PdfLine]] = []
        for before, line in zip([None, *lines], lines, strict=False):
            if before is None or line.page != before.page or before.top - line.top > self.row_gap:
                runs.append([])
            runs[-1].append(line)
        return runs


@dataclasses.dataclass(frozen=True, kw_only=True)
class Pdf:
    """A PDF's text layer, its records read out of its lines by *records*, laid out by *layout* if one is given.

    No header names a PDF's columns: each record holds its cells by field name, and the grid's header is the row
    struct's labels. A record naming a field the struct lacks is a fault of the reader, raised as ``LayoutError``.
    """

    #: A PDF's text is in the encodings its fonts declare: its reader takes no ``Transcoded`` source.
    decodes: typing.ClassVar[bool] = True
    records: Records = dataclasses.field(kw_only=False)
    layout: Layout | None = None

    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the records as a grid under the struct's labels."""
        from flatread._pdf import text_layer  # noqa: PLC0415 (the pdf extra loads only when a PDF is read)

        lines = text_layer(stream.read())
        if self.layout is not None:
            lines = self.layout.lines(lines)
        records = self.records.records(lines, self.layout, read)
        fields = list(read.columns)
        for n, record in enumerate(records, 1):
            if unknown := record.keys() - read.columns.keys():
                msg = f"record {n} names fields the row has none of: {sorted(unknown)!r}"
                raise LayoutError(msg)
        return records_of(
            pl.DataFrame(
                [[record.get(field) for field in fields] for record in records],
                schema={read.columns[field].label: pl.String for field in fields},
                orient="row",
            )
        )


@dataclasses.dataclass(frozen=True, kw_only=True)
class Sdmx:
    """An SDMX-ML 1.0 compact data message's data set *data_set*, parsed as it streams: a row per observation or series.

    The row's first field is the attribute naming each series (its key). Under *rows* ``"observations"`` (the default)
    the others are each observation's attributes, a row an observation, each observation holding them alone. Under
    ``"series"`` a row is a series: the others are its attributes, but for a field
    marked ``Annotation(type)``, the text of its annotation of that type (SDMX-ML 1.0's ``common:Annotation``, its
    ``AnnotationType`` then its ``AnnotationText``). Each series carries exactly the struct's attributes, and exactly
    its annotations in the struct's order (a struct of none, no annotation), and its key is unique within its data set.
    A field's attribute is its label as *names* writes it (upper-cased by default: ``series_name`` is
    ``SERIES_NAME``). *root*, *data_set_element*, *observation* and *annotations* are the message's prefixed element
    names, and *namespaces* binds the format's own prefixes beside SDMX-ML 1.0's. The data set read is the
    *data_set_element* whose *id_attribute* (``id``) is *data_set*, and a series is each element in it of the local
    name *series* (``Series``), in whatever namespace. The message is read a series at a time, each cleared once read,
    so a zip's member streams through (``source=Zip(...)``). Every part of the message is checked: its root, each data
    set after the last, a series holding only its annotations and observations, nothing else between them, and the
    data set read holding a series. A prefix none binds, *rows* of neither kind, or a key read from an annotation
    raises ``LayoutError`` when built.
    """

    #: A message is read in the encoding its XML declaration names: its reader takes no ``Transcoded`` source.
    decodes: typing.ClassVar[bool] = True
    data_set: str
    root: str
    data_set_element: str
    observation: str
    annotations: str
    namespaces: Mapping[str, str] = dataclasses.field(default_factory=dict)
    names: Callable[[str], str] = str.upper
    series: str = "Series"
    id_attribute: str = "id"
    rows: typing.Literal["observations", "series"] = "observations"

    def __post_init__(self) -> None:
        _freeze(self)
        for name in (self.root, self.data_set_element, self.observation, self.annotations):
            self._tag(name)
        if self.rows not in ("observations", "series"):
            msg = f"an Sdmx reads a row per observation or per series, not {self.rows!r}"
            raise LayoutError(msg)

    def check(self, columns: Sequence[Column], table: TableFinder) -> None:
        """Raise ``LayoutError`` for a series' key read from an annotation: a series' key is one of its attributes."""
        del table
        if columns and columns[0].annotation is not None:
            msg = f"the field {columns[0].field!r} is the series' key, an attribute, so it takes no Annotation"
            raise LayoutError(msg)

    def _namespaces(self) -> dict[str, str]:
        from flatread._sdmx import _NAMESPACES  # noqa: PLC0415 (the xml extra loads only when SDMX is read)

        return {**_NAMESPACES["1.0"], **self.namespaces}

    def _tag(self, name: str) -> str:
        prefix, _, local = name.partition(":")
        namespaces = self._namespaces()
        if prefix not in namespaces:
            msg = f"the element {name!r} writes a prefix the format's namespaces do not bind"
            raise LayoutError(msg)
        return f"{{{namespaces[prefix]}}}{local}"

    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the data set's observations (each its series' key and its attributes) or series, under the labels."""
        from lxml import etree  # noqa: PLC0415 (the xml extra loads only when SDMX is read)

        if self.rows == "series":
            return self._series(stream, read)
        namespaces = self._namespaces()
        labels = [column.label for column in read.columns.values()]
        key, *attributes = [self.names(label) for label in labels]
        paths = [
            etree.XPath(f"{self.observation}/@{a}", namespaces=namespaces, smart_strings=False) for a in attributes
        ]
        count = etree.XPath(f"count({self.observation}/@*)", namespaces=namespaces)
        notes = self._tag(self.annotations)
        keys: list[str] = []  # each series' key, a series of observations once
        counts: list[int] = []
        held: list[list[object]] = [[] for _ in attributes]
        name = read.member or "the body"
        for series in self._each(stream, name):
            if (series_key := series.get(key)) is None:
                msg = f"a series of the {self.data_set} data set of {name} carries no {key}"
                raise UnknownLayoutError(msg)
            found = [cells for path in paths if isinstance(cells := path(series), list)]
            observations = len(series) - (series.find(notes) is not None)
            if count(series) != len(attributes) * observations or [len(c) for c in found] != [observations] * len(
                attributes
            ):
                msg = (
                    f"an observation of the series {series_key!r} of the {self.data_set} data set of {name}"
                    f" carries other than {attributes}"
                )
                raise UnknownLayoutError(msg)
            if observations:  # a series of none is no row, whatever a polars release's explode makes of an empty list
                keys.append(series_key)
                counts.append(observations)
            for column, cells in zip(held, found, strict=True):
                column.extend(cells)
        # A key a series, repeated for its observations in polars: no Python string an observation.
        repeated = pl.lit(pl.Series(keys, dtype=pl.String)).repeat_by(pl.lit(pl.Series(counts, dtype=pl.UInt32)))
        cells = {label: pl.Series(column, dtype=pl.String) for label, column in zip(labels[1:], held, strict=True)}
        return records_of(pl.DataFrame({labels[0]: pl.select(repeated.explode()).to_series(), **cells}))

    def _series(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the data set's series, each its attributes and its annotations' texts, every series' key once."""
        columns = list(read.columns.values())
        labels = [column.label for column in columns]
        attributes = sorted(self.names(column.label) for column in columns if column.annotation is None)
        kinds = [column.annotation for column in columns if column.annotation is not None]
        tags = [self._tag(name) for name in (self.annotations, *_ANNOTATION)]
        key = self.names(labels[0])
        held: list[list[str | None]] = [[] for _ in labels]
        name = read.member or "the body"
        for series in self._each(stream, name):
            where = f"the series {series.get(key)!r} of the {self.data_set} data set of {name}"
            if sorted(series.attrib) != attributes:
                msg = f"{where} carries {sorted(series.attrib)!r}, not {attributes!r}"
                raise UnknownLayoutError(msg)
            if (texts := _annotated(series, kinds, *tags)) is None:
                msg = f"{where} lacks its annotations {kinds!r}"
                raise UnknownLayoutError(msg)
            described = iter(texts)
            for cells, column in zip(held, columns, strict=True):
                cells.append(next(described) if column.annotation is not None else series.get(self.names(column.label)))
        frame = pl.DataFrame(dict(zip(labels, held, strict=True)), schema=dict.fromkeys(labels, pl.String))
        if len(twice := frame.filter(cs.by_name(labels[0]).is_duplicated())[labels[0]]):
            msg = f"the {self.data_set} data set of {name} lists the series {twice[0]!r} twice"
            raise ReadError(msg)
        return records_of(frame)

    def _each(self, stream: Stream, name: str) -> Iterator[etree._Element]:  # noqa: PLR0912, PLR0915 (one pass checks every part)
        """Yield each series of the data set read, every part of the message checked; each is cleared after."""
        from lxml import etree  # noqa: PLC0415

        from flatread._sdmx import _between_sets, _blank, _drop_read, _Metered, _only_series  # noqa: PLC0415
        from flatread._xml import _malformed  # noqa: PLC0415

        namespaces = self._namespaces()
        data_set, root_tag = self._tag(self.data_set_element), self._tag(self.root)
        notes = self._tag(self.annotations)
        junk = etree.XPath(
            f"count({self.observation}/node()) + count(text()[normalize-space()])", namespaces=namespaces
        )
        # Counted in libxml2: findall would make a Python element of every observation, only to count them.
        observations = etree.XPath(f"count({self.observation})", namespaces=namespaces)
        metered = _Metered(name, stream)  # ty: ignore[invalid-argument-type] (any stream with read())
        sets: list[str] = []
        found = 0
        last: etree._Element | None = None
        parsed = etree.iterparse(
            metered,
            events=("start", "end"),
            tag=(data_set, f"{{*}}{self.series}"),
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        )
        try:
            for event, element in ((e, el) for e, el in parsed if etree.iselement(el)):
                if not sets and (root := element.getroottree().getroot().tag) != root_tag:
                    msg = f"the root of {name} is <{root}>, not <{root_tag}>"
                    raise UnknownLayoutError(msg)
                if element.tag == data_set:
                    if event == "start":
                        _between_sets(element, data_set, name, first=not sets)
                        sets.append(element.get(self.id_attribute, ""))
                    else:
                        _only_series(element, self.series, sets[-1], name)
                        if last is not None and (parent := last.getparent()) is not None:
                            parent.remove(last)
                        last = element
                    continue
                metered.series(started=event == "start")
                if event == "start":
                    continue
                parent = element.getparent()
                if parent is None or parent.tag != data_set:
                    msg = f"a <{element.tag}> of {name} sits outside any <{data_set}>"
                    raise UnknownLayoutError(msg)
                if sets[-1] == self.data_set:
                    note = element.find(notes)
                    if (
                        junk(element)
                        or len(element) != typing.cast("float", observations(element)) + (note is not None)
                        or (note is not None and note.getprevious() is not None)
                    ):
                        msg = (
                            f"a series of the {self.data_set} data set of {name}"
                            " holds other than its annotations and observations"
                        )
                        raise UnknownLayoutError(msg)
                    found += 1
                    yield element
                tail = element.tail
                element.clear()
                element.tail = tail
                _drop_read(element, parent, self.series, sets[-1], name)
        except etree.XMLSyntaxError as e:
            raise _malformed(name, e, metered.end) from e
        if last is not None and (last.getnext() is not None or not _blank(last.tail)):
            msg = f"{name} holds other than data sets after its last"
            raise UnknownLayoutError(msg)
        if self.data_set not in sets:
            msg = f"{name} holds no {self.data_set} data set; it holds {sets!r}"
            raise UnknownLayoutError(msg)
        if not found:
            msg = f"the {self.data_set} data set of {name} holds no series"
            raise ReadError(msg)


#: SDMX-ML 1.0's annotation, and its type's and text's elements, each in the common namespace.
_ANNOTATION: typing.Final = ("common:Annotation", "common:AnnotationType", "common:AnnotationText")


def _annotated(series: etree._Element, kinds: Sequence[str], *tags: str) -> list[str] | None:
    """Return the texts of *series*' annotations, one of each of *kinds* in order; ``None`` where they are not those.

    *tags* are the series' annotations element's and :data:`_ANNOTATION`'s, as lxml writes them. A series of no
    annotations element holds none, as one of an empty one does.
    """
    from flatread._sdmx import _blank  # noqa: PLC0415 (the xml extra loads only when SDMX is read)

    notes_tag, annotation, kind_tag, text_tag = tags
    if (notes := series.find(notes_tag)) is None:
        return None if kinds else []
    if len(notes) != len(kinds) or not _blank(notes.text):
        return None
    texts: list[str] = []
    for note, kind in zip(notes, kinds, strict=True):
        parts = list(note)
        if (
            note.tag != annotation
            or [part.tag for part in parts] != [kind_tag, text_tag]
            or parts[0].text != kind
            or any(len(part) for part in parts)
            or not all(_blank(text) for text in (note.text, note.tail, *(part.tail for part in parts)))
        ):
            return None
        texts.append(parts[1].text or "")
    return texts


@dataclasses.dataclass(frozen=True, kw_only=True)
class Derived:
    """A file another reader reads first, its frame then made the row's text cells by *shape*.

    *shape* takes the inner reader's frame and that read's context (its trailer's match) and returns a String frame of
    the row's labels. For a table the file lays out in a way only its whole shows (each index then its estimates). The
    inner read is :func:`flatread.extend.frame_and_context`'s, as a stage of one's own built on a reader reads.
    """

    inner: Reader[typing.Any]
    shape: Callable[[pl.DataFrame, ReadContext], pl.DataFrame]

    def __post_init__(self) -> None:
        from flatread._reader import Reader  # noqa: PLC0415 (the reader module builds on this one)

        if not isinstance(self.inner, Reader):
            msg = f"Derived reads its file through another reader first, not {self.inner!r}"
            raise LayoutError(msg)
        if not callable(self.shape):
            msg = f"Derived's shape makes the inner reader's frame the row's cells: a callable, not {self.shape!r}"
            raise LayoutError(msg)

    @property
    def decodes(self) -> bool:
        """Whether the inner reader's format decodes its own bytes, as an XML document's does: then so does this one."""
        return bool(getattr(self.inner._format, "decodes", False))  # noqa: SLF001 (the inner reader's stage)

    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the shaped frame as a grid whose header is its columns."""
        from flatread._reader import frame_and_context  # noqa: PLC0415 (the reader module builds on this one)

        frame, inner = frame_and_context(self.inner, stream.read())
        read.matches.update(inner.matches)
        return records_of(self.shape(frame, inner))


# --- Table finders ---


def _check_header_rule(header: HeaderRule | None) -> None:
    """Raise ``LayoutError`` for a finder's *header* rule that is none: it has no ``match()`` and ``check()``."""
    if header is not None:
        _check_stage(header, "match", "header rule", HeaderRule, ("check",))


def _check_blank_rows(format: Parser, finder: str) -> None:  # noqa: A002 (the stage's name)
    """Refuse a *format* whose ``blank_rows`` is not ``"refuse"`` under a finder that decides its blank rows itself.

    *finder* says what the finder does with one (``a Cut drops a table's empty rows itself``): the rule never reads.
    """
    if (blank_rows := getattr(format, "blank_rows", "refuse")) != "refuse":
        msg = f"{finder}, so it reads no format's blank_rows={blank_rows!r}"
        raise LayoutError(msg)


def _check_finder(finder: TableFinder, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's)
    """Call *finder*'s ``check(columns, format)``, where it has one, as a reader does when it is built."""
    if (check := getattr(finder, "check", None)) is not None:
        check(columns, format)


def _finders(finder: TableFinder) -> Iterator[TableFinder]:
    """Yield *finder* and each finder it hands its grid on to, outermost first (a ``Given``'s own *table*)."""
    yield finder
    while isinstance(finder, (Given, Beside, Sectioned, Trailer)):
        finder = finder.table
        yield finder


def _header_table(
    grid: Grid, read: ReadContext, *, strip: bool = False, header_rule: HeaderRule | None = None
) -> Table:
    """Return *grid*'s table: its first row the header (or the header its format states), every other row a row.

    With *strip*, each header cell is read stripped of its whitespace. A line wider than the header holds its surplus
    cells in the field *read* names spilled (:func:`_spilled`), whose column *header_rule* finds as it reads the header.
    """
    if isinstance(grid, Cells) and grid.header is not None:
        return _named(grid, grid.text.columns, list(grid.header))
    if not grid.height:
        msg = "the body is empty"
        raise EmptyBodyError(msg)
    if isinstance(grid, Lines):
        if grid.raw[0] == "":
            number = int(grid.numbers[0])
            msg = (
                "the body opens with a blank line, not its header"
                if number == 1
                else f"row {number} is blank, not the header"
            )
            raise UnknownLayoutError(msg, row=number)
        width = int(grid.widths[0])
        if not width:  # a line its format did not lay out (a fixed-width one of another length)
            number = int(grid.numbers[0])
            msg = f"row {number} {grid.raw[0][:200]!r} is not laid out as the header"
            raise RaggedRowError(msg, row=number)
        header = [(cell or "").strip() if strip else cell or "" for cell in grid.cells.row(0)[:width]]
        rows = grid.slice(1)
        if read.spilled is not None:
            rows = _spilled(rows, header, read.columns[read.spilled], header_rule)
        rows = _laid(rows, width, "the header's")
        _check_header(header)
        cells = rows.cells.select(rows.cells.columns[:width])
        return Table(cells.rename(dict(zip(cells.columns, _unique(header), strict=True))), rows.numbers)
    # A sheet's header runs to its last filled cell; a row holding a cell right of it, or none at all, is no row.
    first = grid.text.row(0)
    width = max((at + 1 for at, cell in enumerate(first) if cell is not None), default=0)
    header = [(cell or "").strip() if strip else cell or "" for cell in first[:width]]
    rows = grid.slice(1)
    past = rows.text.columns[width:]
    beyond = rows.text.select(pl.any_horizontal(pl.col(past).is_not_null())).to_series() if past else None
    if beyond is not None and (wrong := beyond.arg_true()).len():
        row = int(rows.numbers[int(wrong[0])])
        msg = f"row {row} holds a cell right of the header's last, column {width}"
        raise RaggedRowError(msg, row=row)
    kept = rows.text.columns[:width]
    _check_header(header)
    return _blanks(_named(rows, kept, _unique(header)), grid.blank_rows)


def _spilled(rows: Lines, header: Sequence[str], column: Column, header_rule: HeaderRule | None) -> Lines:
    """Return *rows*, each line wider than *header* holding its surplus cells in *column*, as one text.

    The cells from the header's place of *column* on, one more for each the line is wider, are joined back by the
    separator they were split at: the file quotes nothing, so a line's cells are
    its raw text split at it. A line as wide or narrower is as it was, and the header is its rule's to read where no
    line is wider. *column* is found where the rule finds it: its label or one of its alternatives, each header cell
    folded by the rule's *heading* where it has one. A wide line under a header with no one such column raises
    ``UnknownLayoutError``; a grid that holds no separator (a finder's own, built without its format's) ``LayoutError``.
    """
    width = len(header)
    if not (wide := (rows.widths > width).arg_true()).len():
        return rows
    heading = getattr(header_rule, "heading", None) or (lambda cell: cell)
    words = {column.label.partition(_NUL)[0], *column.aliases}
    places = [place for place, cell in enumerate(header) if heading(cell) in words]
    if len(places) != 1:
        row = int(rows.numbers[int(wide[0])])
        msg = (
            f"row {row} is wider than the header {list(header)!r}, which has no one {column.label!r} column to spill"
            " into"
        )
        raise UnknownLayoutError(msg, row=row)
    at = places[0]
    if rows.separator is None:
        msg = (
            "the grid holds no separator to join a wide line's cells back by: a finder of one's own that builds its"
            " Lines keeps its format's (dataclasses.replace(grid, ...))"
        )
        raise LayoutError(msg)
    cells = pl.col("raw").str.split(rows.separator)
    surplus = cells.list.len() - width
    texts = (
        rows.raw.gather(wide)
        .to_frame("raw")
        .select(
            (
                cells.list.get(place)
                if place < at
                else cells.list.slice(at, surplus + 1).list.join(rows.separator)
                if place == at
                else cells.list.get(place - width)  # from the line's end, past its surplus
            )
            .replace("", None)
            .alias(name)
            for place, name in enumerate(rows.cells.columns[:width])
        )
    )
    joined = rows.cells.select(rows.cells[name].clone().scatter(wide, texts[name]) for name in texts.columns)
    return dataclasses.replace(rows, cells=joined, widths=rows.widths.clip(upper_bound=width))


def _blanks(table: Table, blank_rows: typing.Literal["refuse", "drop", "keep"]) -> Table:
    """Return a grid's *table* with its empty rows as *blank_rows* says: refused (naming the first), dropped or kept."""
    if blank_rows == "keep" or not table.cells.width:
        return table
    empty = table.cells.select(pl.all_horizontal(pl.all().is_null())).to_series()
    if not (at := empty.arg_true()).len():
        return table
    if blank_rows == "refuse":
        raise _empty_row(int(table.numbers[int(at[0])]))
    return table.with_frames(
        [None if f is None else f.filter(~empty) for f in table.frames()], table.numbers.filter(~empty)
    )


def _empty_row(row: int) -> ReadError:
    """Return the error refusing *row*, empty inside a table: a sheet's empty row, or a text file's blank line."""
    return ReadError(f"row {row} is empty, and a table's rows run to its end", row=row)


def _laid(rows: Lines, width: int, whose: str) -> Lines:
    """Return *rows*, every line *width* cells wide (*whose* width), each blank one as its grid's *blank_rows* says.

    A blank line is refused, naming it, as a sheet's empty row is (:func:`_blanks`); dropped; or kept, a row of no
    values. Any other line of another width raises ``RaggedRowError``, naming it.
    """
    # A blank line is a row of no text (Lines): a delimited file's of one empty cell, a fixed-width file's of none.
    blank = rows.raw == ""
    wrong = (rows.widths != width) & ~blank
    if rows.blank_rows == "refuse":
        wrong |= blank
    if (at := wrong.arg_true()).len():
        place = int(at[0])
        row = int(rows.numbers[place])
        if blank[place]:
            raise _empty_row(row)
        msg = f"row {row} has {_count(int(rows.widths[place]), 'field')}, not {whose} {width}"
        raise RaggedRowError(msg, row=row)
    if rows.blank_rows == "keep" or not blank.any():
        return rows
    kept = ~blank
    cells, widths, raw, numbers = (part.filter(kept) for part in (rows.cells, rows.widths, rows.raw, rows.numbers))
    return dataclasses.replace(rows, cells=cells, widths=widths, raw=raw, numbers=numbers)


def _named(grid: Cells, kept: Sequence[str], labels: Sequence[str]) -> Table:
    """Return *grid*'s columns *kept* as a table, each frame's columns named *labels*."""
    names = dict(zip(kept, labels, strict=True))

    def named(frame: pl.DataFrame | None) -> pl.DataFrame | None:
        return None if frame is None else frame.select(kept).rename(names)

    return Table(
        typing.cast("pl.DataFrame", named(grid.text)),
        grid.numbers,
        named(grid.kinds),
        named(grid.floats),
        named(grid.moments),
    )


def _check_header(header: Sequence[str]) -> None:
    if any(_NUL in cell for cell in header):
        msg = f"the header {list(header)!r} holds a NUL, which no heading does"
        raise UnknownLayoutError(msg)


def _unique(header: Sequence[str]) -> list[str]:
    """Return *header* with a repeated label's later columns named by it, a NUL and its count, apart."""
    seen: dict[str, int] = {}
    named = []
    for label in header:
        seen[label] = seen.get(label, -1) + 1
        named.append(f"{label}{_NUL}{seen[label]}" if seen[label] else label)
    return named


def _matched(table: Table, header: HeaderRule | None, read: ReadContext) -> Table:
    """Return *table* under the struct's labels by its *header* rule, or as its header writes them for none."""
    return table if header is None else header.match(table, read)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Header:
    """The table is the grid: its first row the header, every row below it a row.

    A line's row is as wide as the header, unless it is blank and its format drops or keeps a blank line (the
    *blank_rows* of ``Csv``, ``Text`` or ``Fixed``); a sheet's header runs to its last filled cell, and a row of the
    sheet must hold no cell right of it and some cell under it, unless the sheet drops or keeps an empty row
    (``Sheet``'s *blank_rows*). The header is the struct's labels in order, unless a *header* rule reads it
    (:class:`Headers`, :class:`Named`), as it does under every finder. A *header_row* past the first (from 1) drops the
    rows above it unread (a title, a source): the grid's table starts there. With *strip*, each header cell is read
    stripped of its whitespace (EIA pads some headings), whatever reads it after: the struct's labels in order, a rule,
    or a shape's keys.
    """

    header_row: int = 1
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False
    spills: typing.ClassVar[bool] = True
    header: HeaderRule | None = None
    strip: bool = False

    def __post_init__(self) -> None:
        _check_header_rule(self.header)
        if self.header_row < 1:
            msg = f"the header row {self.header_row} is no row of a grid, whose rows count from 1"
            raise LayoutError(msg)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the grid's table, from its header row down."""
        if 1 < self.header_row > grid.height:
            msg = f"the body has {_count(grid.height, 'row')}, and its header is row {self.header_row}"
            raise UnknownLayoutError(msg)
        table = _header_table(grid.slice(self.header_row - 1), read, strip=self.strip, header_rule=self.header)
        return _matched(table, self.header, read)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Preamble:
    """A table below a preamble of any length (a title, a source, notes, blank rows): its header found, not placed.

    The header is the first row whose first cell is *label*, by default the first column's no stage states; the rows
    above it are dropped unread, and the table below it read as :class:`Header` reads one. A grid with no such row
    raises ``UnknownLayoutError``. One stage for a CSV's and a sheet's; a preamble whose every row is known is a
    :class:`Titled`'s. With *strip*, each header cell is read stripped of its whitespace, as :class:`Header` reads it,
    the first one too as it is matched against *label*.
    """

    label: str | None = None
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False
    spills: typing.ClassVar[bool] = True
    header: HeaderRule | None = None
    strip: bool = False

    def __post_init__(self) -> None:
        _check_header_rule(self.header)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table under the first row opening with the header's first label."""
        read_columns = [column for column in read.columns.values() if column.field not in read.stated]
        label = self.label if self.label is not None else read_columns[0].label
        first = (grid.cells if isinstance(grid, Lines) else grid.text).get_column("0", default=None)
        if first is not None and self.strip:
            first = first.str.strip_chars()
        found = None if first is None else (first == label).fill_null(value=False).arg_true()
        if found is None or not found.len():
            msg = f"no row opens with the header's first label {label!r}"
            raise UnknownLayoutError(msg)
        table = _header_table(grid.slice(int(found[0])), read, strip=self.strip, header_rule=self.header)
        return _matched(table, self.header, read)


def _counted(match: re.Match[str], what: str) -> int:
    """Return the number of rows a *what*'s ``count`` group states (a trailer's, a title's), or raise ``ReadError``."""
    if (text := match["count"]) is None or not (text.isascii() and text.isdigit()):
        msg = f"the {what}'s count {text!r} is not a number of rows"
        raise ReadError(msg)
    return int(text)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Trailer:
    """The file's last line is a trailer (a record count, a stamp), its text fullmatching *pattern*, not a row.

    The grid is cut at the trailer, and *table* (:class:`Header` by default) finds the table in the rows above it, as
    :class:`Given` and :class:`Sectioned` hand theirs on: ``Trailer(pattern, table=Titled([...]))`` reads a table
    below titles, ``Trailer(pattern, table=Header(header=Named(), strip=True))`` one whose header a rule reads. A group
    ``count`` is the number of rows *table* finds, checked; a group named for a field is that field's text on every row
    (an error typing it names the trailer's line); an unnamed group states nothing (a later stage reads the match:
    ``read.matches["trailer"]``). The trailer is what a cut body lacks, so it vouches for a table of no rows; a body
    that is its trailer alone holds no header above it, and raises ``UnknownLayoutError``, unless *table* finds a table
    of no rows there (a :class:`Headerless` one). A blank line after the trailer is as its format's ``blank_rows``
    says: ``"refuse"`` raises ``ReadError``, naming it; ``"drop"`` and ``"keep"`` read no row from it. A field both the
    trailer's groups and *table* state, or a ``Trailer`` as *table* or under a finder *table* hands the grid on to (a
    file has one last line: a :class:`Report` reads several of framing), raises ``LayoutError`` when the reader is
    built.
    """

    pattern: re.Pattern[str] = dataclasses.field(kw_only=False)
    table: TableFinder = dataclasses.field(default_factory=Header)
    vouches: typing.ClassVar[bool] = True

    def __post_init__(self) -> None:
        _check_stage(self.table, "find", "table finder", TableFinder, ("stated", "vouches"))

    @property
    def stated(self) -> frozenset[str]:
        """The fields the trailer's groups name, and those the table's own finder states."""
        return self._groups | self.table.stated

    @property
    def _groups(self) -> frozenset[str]:
        """The fields the trailer's groups name: every named group but ``count``."""
        return frozenset(self.pattern.groupindex.keys() - {"count"})

    @property
    def header(self) -> HeaderRule | None:
        """The header rule the table's own finder reads its header by, which the reader checks when it is built."""
        return getattr(self.table, "header", None)

    @property
    def by_name(self) -> bool:
        """Whether the table's own finder finds a column by its label (a ``Found``); its header rule says its own."""
        return bool(getattr(self.table, "by_name", False))

    @property
    def spills(self) -> bool:
        """Whether the table's own finder joins a wide line back into a ``Spilled`` field."""
        return bool(getattr(self.table, "spills", False))

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` for a Trailer as its table or a field both state, then hand its finder the check."""
        if any(isinstance(finder, Trailer) for finder in _finders(self.table)):
            msg = (
                "a file has one trailer, its last line: a Trailer's table is no Trailer, nor a finder over one, and a"
                " Report reads framing"
            )
            raise LayoutError(msg)
        if twice := sorted(self._groups & self.table.stated):
            msg = f"the fields {twice} are stated by the trailer's groups and its table finder both"
            raise LayoutError(msg)
        _check_finder(self.table, columns, format)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table its finder finds above the grid's trailer, noting the trailer's match and what it states."""
        filled = (grid.raw != "").arg_true()  # the trailer is the last line holding text: blank lines may follow it
        at = int(filled[-1]) if filled.len() else -1
        last = grid.raw[at] if at >= 0 else ""
        if at < 0 or (match := self.pattern.fullmatch(last)) is None:
            msg = f"the last line {last!r} is not the file's trailer: the body was cut"
            raise TruncatedFileError(msg)
        row = int(grid.numbers[at])
        read.stated.update({field: match[field] for field in self._groups})
        read.stated_at.update(dict.fromkeys(self._groups, row))
        above = grid.slice(0, at)
        try:
            table = self.table.find(above, read)
        except ReadError as e:
            if above.height:
                raise
            msg = f"the body is its trailer {last!r} alone: no header stands above it"
            raise UnknownLayoutError(msg, row=row) from e
        # Noted once its finder has run: a Titled would check this count too, as a title's.
        read.matches["trailer"] = match
        if "count" in self.pattern.groupindex and (counted := _counted(match, "trailer")) != table.cells.height:
            msg = f"the trailer counts {_count(counted, 'row')}, and the body holds {table.cells.height}"
            raise ControlTotalError(msg)
        if at + 1 < grid.height and grid.blank_rows == "refuse":
            blank = int(grid.numbers[at + 1])
            msg = f"row {blank} is blank, after the trailer on row {row}: its format's blank_rows refuses one"
            raise ReadError(msg, row=blank)
        return table


@dataclasses.dataclass(frozen=True, kw_only=True)
class Noted:
    """A table with notes under it (a ``Source:`` line, a ``Notes:`` heading, disclosures), the notes dropped.

    Its header is row *header_row* (from 1), and its rows run to the first row holding nothing past its first column
    (*ends* ``"bare"``), or to the first whose first cell is no date cell (``"undated"``, a sheet's dated rows: a row
    of empty values is still a row). Below it only the first column holds anything, the
    notes; a cell past it there is a row the table lost, and raises, naming its row. The table is read as
    :class:`Header` reads one, a *header* rule reading its header, and with *strip* each header cell stripped of its
    whitespace.
    """

    header_row: int = 1
    ends: typing.Literal["bare", "undated"] = "bare"
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False
    spills: typing.ClassVar[bool] = True
    header: HeaderRule | None = None
    strip: bool = False

    def __post_init__(self) -> None:
        _check_header_rule(self.header)
        if self.header_row < 1:
            msg = f"the header row {self.header_row} is no row of a grid, whose rows count from 1"
            raise LayoutError(msg)
        if self.ends not in ("bare", "undated"):
            msg = f"a noted table ends at a bare row or an undated one, not {self.ends!r}"
            raise LayoutError(msg)

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` for dated rows under a format that is no sheet's, or one that rules on a blank row."""
        del columns
        if self.ends == "undated" and not isinstance(format, Sheet):
            msg = "a table of dated rows is a sheet's, whose cells say which are dates"
            raise LayoutError(msg)
        _check_blank_rows(format, "a Noted table ends at its first empty row")

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table above the notes, refusing a cell past the first column among them."""
        if grid.height < self.header_row:
            msg = f"the body has {_count(grid.height, 'row')}, and its header is row {self.header_row}"
            raise UnknownLayoutError(msg)
        below = grid.slice(self.header_row)
        text = below.cells if isinstance(below, Lines) else below.text
        ended = self._ended(below, text)
        end = int(ended.arg_true()[0]) if ended.any() else below.height
        notes = text.slice(end)
        rest = notes.columns[1:]
        if rest and (held := notes.select(pl.any_horizontal(pl.col(rest).str.strip_chars() != "")).to_series()).any():
            row = int(below.numbers[end + int(held.arg_true()[0])])
            ends = int(below.numbers[end])
            msg = f"row {row} holds a cell past its first column under the table, ending at row {ends}: notes go there"
            raise ReadError(msg, row=row)
        rows = grid.slice(self.header_row - 1, self.header_row + end)
        return _matched(_header_table(rows, read, strip=self.strip, header_rule=self.header), self.header, read)

    def _ended(self, below: Grid, text: pl.DataFrame) -> pl.Series:
        """Return, for each row below the header, whether it is past the table's end."""
        if self.ends == "undated":  # a sheet's grid, as the reader checks when it is built
            kinds = typing.cast("Cells", below).kinds
            assert kinds is not None  # noqa: S101 (a sheet of rows has columns, each cell of its kind)
            lead: pl.Series = kinds.get_column("0")
            return lead.ne_missing("moment")
        rest = [pl.col(name).is_null() | (pl.col(name).str.strip_chars() == "") for name in text.columns[1:]]
        if not rest:
            return pl.repeat(value=True, n=below.height, eager=True)
        return text.select(pl.all_horizontal(rest)).to_series()


@dataclasses.dataclass(frozen=True, kw_only=True)
class Headerless:
    """A file of rows alone, no header: each row's cells are *fields*' columns, in order, every row as wide.

    *fields* are the row struct's fields the cells hold; ``None`` takes every field no stage states (and no
    ``Numbered`` one, which no cell holds), in the struct's order. A line of another width raises ``RaggedRowError``,
    naming its row; a sheet's row may hold no cell right of the table's last column, and its columns are the sheet's
    first. An empty row, or a blank line, is refused, dropped or kept as its format's *blank_rows* says. The
    *skip* rows above the table are dropped unread (a header the reader does not read); each row keeps its number in
    the file.
    """

    fields: Sequence[str] | None = None
    skip: int = 0
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False

    def __post_init__(self) -> None:
        _freeze(self)
        if self.skip < 0:
            msg = f"a headerless table skips no rows or some above it, not {self.skip}"
            raise LayoutError(msg)
        if self.fields is not None and (not self.fields or len(set(self.fields)) != len(self.fields)):
            msg = f"a headerless file's cells are distinct fields, not {list(self.fields)!r}"
            raise LayoutError(msg)

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` for one of *fields* that is none of *columns*, the fields read from the cells."""
        del format
        if self.fields is not None and (stray := [f for f in self.fields if f not in {c.field for c in columns}]):
            msg = f"the fields {stray} are no fields of the row read from its cells"
            raise LayoutError(msg)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return every row of the grid below the skipped as a row, its cells under the fields' labels."""
        grid = grid.slice(self.skip)
        fields = self.fields
        if fields is None:
            fields = [field for field in read.columns if field not in read.stated]
        labels = [read.columns[field].label for field in fields]
        width = len(labels)
        if isinstance(grid, Lines):
            grid = _laid(grid, width, "the file's")
            # A grid narrower than the table lays no line across it (no rows, or blank lines kept): its cells are none.
            cells = grid.cells.select(grid.cells.columns[:width]).with_columns(
                pl.lit(None, pl.String).alias(str(at)) for at in range(grid.cells.width, width)
            )
            return Table(cells.rename(dict(zip(cells.columns, labels, strict=True))), grid.numbers)
        past = grid.text.columns[width:]
        if past and (held := grid.text.select(pl.any_horizontal(pl.col(past).is_not_null())).to_series()).any():
            row = int(grid.numbers[int(held.arg_true()[0])])
            msg = f"row {row} holds a cell right of the table's last column, column {width}"
            raise RaggedRowError(msg, row=row)
        if grid.text.width < width:  # a sheet whose last columns hold nothing: fastexcel loads none of them
            filler = [str(at) for at in range(grid.text.width, width)]

            def widened(frame: pl.DataFrame | None, dtype: pl.DataType | type[pl.DataType]) -> pl.DataFrame | None:
                return None if frame is None else frame.with_columns(pl.lit(None, dtype).alias(n) for n in filler)

            text, kinds, floats, moments = (
                widened(frame, dtype)
                for frame, dtype in zip((grid.text, grid.kinds, grid.floats, grid.moments), _LACKED, strict=True)
            )
            text = typing.cast("pl.DataFrame", text)
            grid = dataclasses.replace(grid, text=text, kinds=kinds, floats=floats, moments=moments)
        return _blanks(_named(grid, [str(at) for at in range(width)], labels), grid.blank_rows)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Given:
    """Fields the reader knows for every row of the file it reads (the table a file is of), stated, never read.

    *values* are each field's text, typed as the field; *table* finds the table, whose header lacks them. A value its
    field refuses, which every read would, or a field *table* states too, raises ``LayoutError`` when the reader is
    built.
    """

    values: Mapping[str, str | None] = dataclasses.field(kw_only=False)
    table: TableFinder = dataclasses.field(default_factory=Header)

    def __post_init__(self) -> None:
        _check_stage(self.table, "find", "table finder", TableFinder, ("stated", "vouches"))
        object.__setattr__(self, "values", _FrozenMapping(self.values))  # its own, read-only
        for field, value in self.values.items():
            if value is not None and not isinstance(value, str):
                msg = f"the given value {value!r} of {field!r} is no text, its field's cells' kind"
                raise LayoutError(msg)

    @property
    def stated(self) -> frozenset[str]:
        """The given fields, and those the table's own finder states."""
        return self.table.stated | frozenset(self.values)

    @property
    def vouches(self) -> bool:
        """Whether the table's own finder vouches for a table of no rows."""
        return self.table.vouches

    @property
    def header(self) -> HeaderRule | None:
        """The header rule the table's own finder reads its header by, which the reader checks when it is built."""
        return getattr(self.table, "header", None)

    @property
    def by_name(self) -> bool:
        """Whether the table's own finder finds a column by its label (a ``Found``); its header rule says its own."""
        return bool(getattr(self.table, "by_name", False))

    @property
    def spills(self) -> bool:
        """Whether the table's own finder joins a wide line back into a ``Spilled`` field."""
        return bool(getattr(self.table, "spills", False))

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` for a field given and stated by the table's own finder too, then hand it the check.

        The given fields are none of *columns*.
        """
        if twice := sorted(self.values.keys() & self.table.stated):
            msg = f"the fields {twice} are given and stated by its table finder both, whose value would be read"
            raise LayoutError(msg)
        _check_finder(self.table, columns, format)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table its finder finds, the given fields stated."""
        read.stated.update(self.values)  # each a field of the row's: the reader refuses another when it is built
        read.stated_at.update(dict.fromkeys(self.values, "the given values"))
        return self.table.find(grid, read)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Beside:
    """A sheet's table with more beside it (a second list, a note, a work column): only the table's columns are read.

    They are the sheet's first columns (``A`` on), one for each of the struct's fields *table* does not state, unless
    *at* names them: the table's own columns, from 0 (``A`` is 0), in its fields' order, so a table may start right of
    others or skip a spacer. Every other column is dropped before *table* (:class:`Header` by default, or
    :class:`Noted` for a table with notes under it) finds the table in what is left. A grid narrower than its table's
    columns raises ``UnknownLayoutError``.
    """

    at: Sequence[int] | None = None
    table: TableFinder = dataclasses.field(default_factory=Header)

    def __post_init__(self) -> None:
        _freeze(self)
        _check_stage(self.table, "find", "table finder", TableFinder, ("stated", "vouches"))
        if self.at is not None and (
            not self.at or any(place < 0 for place in self.at) or len(set(self.at)) != len(self.at)
        ):
            msg = f"a table's columns are distinct places from 0, not {list(self.at)!r}"
            raise LayoutError(msg)

    @property
    def stated(self) -> frozenset[str]:
        """The fields the table's own finder states."""
        return self.table.stated

    @property
    def vouches(self) -> bool:
        """Whether the table's own finder vouches for a table of no rows."""
        return self.table.vouches

    @property
    def header(self) -> HeaderRule | None:
        """The header rule the table's own finder reads its header by, which the reader checks when it is built."""
        return getattr(self.table, "header", None)

    @property
    def by_name(self) -> bool:
        """Whether the table's own finder finds a column by its label (a ``Found``); its header rule says its own."""
        return bool(getattr(self.table, "by_name", False))

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` under a format that is no sheet's, then hand the check to the table's own finder."""
        if not isinstance(format, Sheet):
            msg = "a table beside others is a sheet's, whose columns stand apart"
            raise LayoutError(msg)
        _check_finder(self.table, columns, format)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table found in the grid's table columns alone."""
        assert isinstance(grid, Cells)  # noqa: S101 (a sheet's, as the reader checks when it is built)
        places = list(
            range(len(read.columns.keys() - self.stated - read.stated.keys())) if self.at is None else self.at
        )
        if wanting := [place for place in places if place >= grid.text.width]:
            msg = f"the sheet has {grid.text.width} columns, and the table's column {wanting[0]} is not one of them"
            raise UnknownLayoutError(msg)
        kept = [str(place) for place in places]
        names = {name: str(at) for at, name in enumerate(kept)}

        def cut(frame: pl.DataFrame | None) -> pl.DataFrame | None:
            return None if frame is None else frame.select(kept).rename(names)

        text = typing.cast("pl.DataFrame", cut(grid.text))
        raw = text.select(pl.concat_str(pl.all().fill_null(""), separator="\t").str.strip_chars_end("\t")).to_series()
        cells = dataclasses.replace(
            grid,
            text=text,
            raw=raw.alias("raw"),
            kinds=cut(grid.kinds),
            floats=cut(grid.floats),
            moments=cut(grid.moments),
        )
        return self.table.find(cells, read)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Sectioned:
    """A file of several tables one after another (EIA's ``table1.csv``), each opening with its own header line.

    A row opens a table where its raw text fullmatches *pattern* (a CSV's line, a sheet's cells joined by tabs, as
    :class:`Titled` reads them); the grid opens with one and holds *count* of them, or raises ``UnknownLayoutError``.
    Table *at* (from 0) is its rows from its header line to the next table's, in which *table* (:class:`Header` by
    default) finds the table. Its rows keep their numbers in the file. Raises ``LayoutError`` when built for a pattern
    not compiled from ``str``, or an *at* that is no table of *count*.
    """

    pattern: re.Pattern[str] = dataclasses.field(kw_only=False)
    at: int = 0
    count: int = 1
    table: TableFinder = dataclasses.field(default_factory=Header)

    def __post_init__(self) -> None:
        if not (isinstance(self.pattern, re.Pattern) and isinstance(self.pattern.pattern, str)):
            msg = f"a table's header line is matched by a regex compiled from str, not {self.pattern!r}"
            raise LayoutError(msg)
        if not 0 <= self.at < self.count:
            msg = f"the file's {self.count} tables have no table {self.at}"
            raise LayoutError(msg)
        _check_stage(self.table, "find", "table finder", TableFinder, ("stated", "vouches"))

    @property
    def stated(self) -> frozenset[str]:
        """The fields the table's own finder states."""
        return self.table.stated

    @property
    def vouches(self) -> bool:
        """Whether the table's own finder vouches for a table of no rows."""
        return self.table.vouches

    @property
    def header(self) -> HeaderRule | None:
        """The header rule the table's own finder reads its header by, which the reader checks when it is built."""
        return getattr(self.table, "header", None)

    @property
    def by_name(self) -> bool:
        """Whether the table's own finder finds a column by its label (a ``Found``); its header rule says its own."""
        return bool(getattr(self.table, "by_name", False))

    @property
    def spills(self) -> bool:
        """Whether the table's own finder joins a wide line back into a ``Spilled`` field."""
        return bool(getattr(self.table, "spills", False))

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Hand the reader's check to the table's own finder."""
        _check_finder(self.table, columns, format)

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table its finder finds in table *at*'s rows."""
        if (regexes := _polars_lines([self.pattern], grid.raw)) is not None:
            starts = grid.raw.str.contains(regexes[0]).arg_true().to_list()
        else:  # a pattern polars' engine might read otherwise: Python's, row by row
            starts = [at for at, raw in enumerate(grid.raw.to_list()) if self.pattern.fullmatch(raw)]
        if starts[:1] != [0] or len(starts) != self.count:
            rows = grid.numbers.gather(starts).to_list()
            msg = f"the body has {_count(len(starts), 'table')}, at rows {rows}, not {self.count} from its first row"
            raise UnknownLayoutError(msg)
        return self.table.find(grid.slice(starts[self.at], (*starts, grid.height)[self.at + 1]), read)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Titled:
    """The table sits below title rows, each row's raw text fullmatching its title in *titles*, in order.

    The header is the row below the last title. A title states the fields its named groups name, on every row (an
    as-of date), and a group ``count`` is the number of rows, checked. The same finder serves any format: a CSV's raw
    row is its line, a sheet's its cells joined by tabs (an empty row is ``re.compile("")``). With *strip*, each header
    cell is read stripped of its whitespace, as :class:`Header` reads it.
    """

    titles: Sequence[re.Pattern[str]] = dataclasses.field(kw_only=False)
    vouches: typing.ClassVar[bool] = False
    spills: typing.ClassVar[bool] = True
    header: HeaderRule | None = None
    strip: bool = False

    def __post_init__(self) -> None:
        _freeze(self)
        _check_header_rule(self.header)
        if not self.titles:
            msg = "Titled names no titles: a table below none is Header()"
            raise LayoutError(msg)

    @property
    def stated(self) -> frozenset[str]:
        """The fields the titles' groups name."""
        return frozenset(group for title in self.titles for group in title.groupindex if group != "count")

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table below the grid's titles, noting what they state."""
        if grid.height <= len(self.titles):
            msg = f"the body has {_count(grid.height, 'row')}, not its {_count(len(self.titles), 'title')} and a header"
            raise UnknownLayoutError(msg)
        for at, title in enumerate(self.titles):
            row = grid.raw[at]
            if (match := title.fullmatch(row)) is None:
                msg = f"row {grid.numbers[at]} {row[:200]!r} is not its title {title.pattern!r}"
                raise UnknownLayoutError(msg, row=int(grid.numbers[at]))
            stated = [group for group in title.groupindex if group != "count"]
            read.stated.update({group: match[group] for group in stated})
            read.stated_at.update(dict.fromkeys(stated, int(grid.numbers[at])))
            read.matches[f"title {at}"] = match
        rows = grid.slice(len(self.titles))
        table = _matched(_header_table(rows, read, strip=self.strip, header_rule=self.header), self.header, read)
        for match in read.matches.values():
            if "count" in match.re.groupindex and (counted := _counted(match, "title")) != table.cells.height:
                msg = f"a title counts {_count(counted, 'row')}, and the body holds {table.cells.height}"
                raise ControlTotalError(msg)
        return table


@dataclasses.dataclass(frozen=True, kw_only=True)
class Cut:
    """A table cut from an irregular grid, a CSV's or a sheet's: its header in a row, every filled row below it.

    The grid is taken whole: a short row's missing cells are no value, and so is a cell of spaces or one of the file's
    words for none. Its header is in row *header_row* of the file (from 1), to its last filled cell, and its rows are
    every row below it but an empty one, each numbered by its row in the file; a cell past the header's last raises.

    *above* rows right over the header head its columns too (a group over its labels): a cell heads its own column and
    those to its right with none of their own, each column's header its cells top to bottom joined by U+001F, as a
    :class:`Long` shape's keys read them. The header is found, not placed, under *title* (the first row whose first
    cell is it, alone: the header is the first filled row below) or by *filled*, ``(fewest, short_by)``: the first row
    filling at least *fewest* cells and no more than *short_by* fewer than the fullest. A grid with no such row holds
    no table: no rows, where the reader takes a table of none (``empty``), and refused otherwise.

    *ends* ``"blank"`` ends the rows at the first empty one (notes or another table below); *band* ``(first, past)``
    cuts the grid's columns to those, ``past`` ``None`` the grid's end (a second table beside it); *full_rows* refuses
    a text file's row narrower than its widest but a blank line. One finder for a CSV's grid and a sheet's, which keeps
    its cells' kinds; a *header* rule reads the header, as under every finder. With *strip*, each header cell is read
    stripped of its whitespace, as :class:`Header` reads it (the rows *above* head their columns stripped).
    """

    header_row: int = 1
    above: int = 0
    title: str | None = None
    filled: tuple[int, int] | None = None
    ends: typing.Literal["end", "blank"] = "end"
    band: tuple[int, int | None] = (0, None)
    full_rows: bool = False
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False
    header: HeaderRule | None = None
    strip: bool = False

    def __post_init__(self) -> None:
        _freeze(self)
        _check_header_rule(self.header)
        if self.header_row < 1:
            msg = f"the header row {self.header_row} is no row of a grid, whose rows count from 1"
            raise LayoutError(msg)
        if (self.title is not None) + (self.filled is not None) + (self.header_row != 1) > 1:
            msg = "a Cut's header is in its header_row, under its title or by how filled it is: one of the three"
            raise LayoutError(msg)
        if self.above and (self.title is not None or self.filled is not None):
            msg = "the rows over a found header are not known to head its columns: above takes a header_row"
            raise LayoutError(msg)
        _check_above(self.above, self.header_row)
        first, past = self.band
        if first < 0 or (past is not None and past <= first):
            msg = f"the band {self.band} is no columns of a grid: its first from 0, and its past after it"
            raise LayoutError(msg)
        if self.filled is not None and (self.filled[0] < 1 or self.filled[1] < 0):
            msg = f"filled {self.filled} is no header's: it fills at least one cell, and no fewer than none short"
            raise LayoutError(msg)
        if self.ends not in ("end", "blank"):
            msg = f"a Cut's rows end at the grid's end or a blank row, not {self.ends!r}"
            raise LayoutError(msg)

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` for a format whose blank rows are not refused: a cut drops its own."""
        del columns
        _check_blank_rows(format, "a Cut drops a table's empty rows itself")

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table cut from the grid."""
        cells = self._cells(grid, read)
        first, past = self.band
        cells = _columns(cells, cells.cells.columns[first:past])
        text = cells.cells
        empty = text.select(pl.all_horizontal(pl.all().is_null())).to_series() if text.width else None
        at = self._header_at(text, empty, read)
        if at is None:
            if not read.empty:
                assert self.filled is not None  # noqa: S101 (only a header found by how filled it is goes unfound)
                msg = f"the grid holds no table: no row of it fills {_count(self.filled[0], 'cell')}, as a header does"
                raise EmptyBodyError(msg)
            return _laid_empty(read)
        header = self._header_of(text, at)
        if self.above and len(set(header)) != len(header):
            msg = f"the header {header} heads two columns alike, which no format of the grid tells apart"
            raise UnknownLayoutError(msg, row=at)
        if header.count("") > 1:
            msg = f"the header {header} leaves two cells empty, which no format of the grid reads"
            raise UnknownLayoutError(msg, row=at)
        below = _sliced(cells, at)
        if self.ends == "blank" and empty is not None and (end := empty.slice(at).arg_true()).len():
            below = _sliced(below, 0, int(end[0]))
        past_cells = below.cells.columns[len(header) :]
        if (
            past_cells
            and (held := below.cells.select(pl.any_horizontal(pl.col(past_cells).is_not_null())).to_series()).any()
        ):
            row = int(below.numbers[int(held.arg_true()[0])])
            msg = f"row {row} holds a cell past the header {header!r}, which no column of the table is"
            raise ReadError(msg, row=row)
        kept = below.cells.columns[: len(header)]
        rows = _columns(below, kept)
        if kept:
            filled = ~rows.cells.select(pl.all_horizontal(pl.all().is_null())).to_series()
            rows = rows.with_frames(
                [None if f is None else f.filter(filled) for f in rows.frames()], rows.numbers.filter(filled)
            )
        _check_header(header)
        named = _unique(header)
        frames = [None if f is None else f.rename(dict(zip(kept, named, strict=True))) for f in rows.frames()]
        return _matched(rows.with_frames(frames, rows.numbers), self.header, read)

    def _cells(self, grid: Grid, read: ReadContext) -> Table:
        """Return *grid* as a table of its columns ``0``, ``1``, ..., a cell of spaces or of a null word none."""
        if isinstance(grid, Lines):
            if self.full_rows and grid.height:
                widest = typing.cast("int", grid.widths.max())
                if (short := ((grid.widths < widest) & (grid.raw != "")).arg_true()).len():
                    at = int(short[0])
                    row = int(grid.numbers[at])
                    msg = f"row {row} has {_count(int(grid.widths[at]), 'field')}, not the widest row's {widest}"
                    raise RaggedRowError(msg, row=row)
            table = Table(grid.cells, grid.numbers)
        else:
            table = Table(grid.text, grid.numbers, grid.kinds, grid.floats, grid.moments)
        nulls = list(read.null_values)
        text = table.cells.with_columns(
            pl.when((pl.all().str.strip_chars() != "") & ~pl.all().is_in(nulls)).then(pl.all()).name.keep()
        )
        return table.with_frames([text, *table.frames()[1:]], table.numbers)

    def _header_at(self, text: pl.DataFrame, empty: pl.Series | None, read: ReadContext) -> int | None:
        """Return the grid row (from 1) of the header, or ``None`` for a grid of no table (by *filled*)."""
        del read
        if self.title is not None:
            if not text.width:
                msg = f"no row is the title {self.title!r} alone"
                raise UnknownLayoutError(msg)
            lead, rest = pl.col(text.columns[0]), pl.exclude(text.columns[0])
            alone = (lead == self.title) & pl.all_horizontal(rest.is_null()) if text.width > 1 else lead == self.title
            if not (titled := text.select(alone.fill_null(value=False)).to_series().arg_true()).len():
                msg = f"no row is the title {self.title!r} alone"
                raise UnknownLayoutError(msg)
            title = int(titled[0])
            assert empty is not None  # noqa: S101 (a grid of columns)
            if not (header := (~empty.slice(title + 1)).arg_true()).len():
                msg = f"the title {self.title!r} has no table below it"
                raise UnknownLayoutError(msg)
            return title + 2 + int(header[0])
        if self.filled is not None:
            fewest, short_by = self.filled
            counts = text.select(pl.sum_horizontal(pl.all().is_not_null())).to_series() if text.width else None
            fullest = typing.cast("int", counts.max()) if counts is not None and counts.len() else 0
            if fullest < fewest:
                return None
            assert counts is not None  # noqa: S101 (a fullest row)
            return int((counts >= max(fewest, fullest - short_by)).arg_true()[0]) + 1
        return self.header_row

    def _header_of(self, text: pl.DataFrame, at: int) -> list[str]:
        """Return the labels the header row *at* writes, to its last filled cell, each under the rows over it."""
        if text.height < at:
            msg = f"the body has {_count(text.height, 'row')}, and its header is row {at}"
            raise UnknownLayoutError(msg)
        rows = [text.row(row) for row in range(at - 1 - self.above, at)]
        if not self.above:
            header: list[str] = [(cell or "").strip() if self.strip else cell or "" for cell in rows[-1]]
            while header and not header[-1]:
                header.pop()
            return header
        cells = [[None if cell is None else cell.strip() or None for cell in row] for row in rows]
        width = max((place + 1 for row in cells for place, cell in enumerate(row) if cell is not None), default=0)
        return _stacked([row[:width] for row in cells])


@dataclasses.dataclass(frozen=True, kw_only=True)
class Found:
    """An export whose header is found below any title lines, each column read by its label.

    The header is the first row with a cell that is a word of the *key* field's label (its ``Label`` and alternatives,
    each cell as *heading* folds it). Each cell of it names a column: one word of a field's label, which is that
    field's column, a field it lacks reading as null. A cell no field's words name, two cells naming one field, a row
    narrower than the header (cut inside its last row), or a value past the header or under a blank header cell raises,
    naming the row. A row of nothing but spaces and ``-`` rules is skipped. *open* reads every header cell as a
    column of its own, as written, for a shape that reads it (an adviser roster's, read long): a blank one names none,
    and what is under it is not the file's. A row whose first cell opens with *section* and holds nothing past it
    states *section_field* for the rows below, the text after the prefix; *numbered_rows* reads a first column with no
    header cell, its cells whole numbers, as the export's own row numbers, no data. A sheet's cells keep their kinds.
    A header and no rows is a table of none, which the reader refuses, as under every finder that reads a header,
    unless it takes one (``Reader(empty=True)``). With *strip*, each header cell is read stripped of its whitespace,
    as :class:`Header` reads it, before *heading* folds it.
    """

    key: str = dataclasses.field(kw_only=False)
    heading: Callable[[str], str] | None = None
    open: bool = False
    section: str = ""
    section_field: str = ""
    numbered_rows: bool = False
    strip: bool = False
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False
    #: A header read by name: a field's Label may name alternatives.
    by_name: typing.ClassVar[bool] = True

    def __post_init__(self) -> None:
        if bool(self.section) != bool(self.section_field):
            msg = (
                "a section's prefix and the field it states go together: set both section and section_field, or neither"
            )
            raise LayoutError(msg)

    def check(self, columns: Sequence[Column], format: Parser) -> None:  # noqa: A002 (the stage's name)
        """Raise ``LayoutError`` for a key or a section field no column is, or a format that rules on a blank row."""
        fields = {column.field for column in columns}
        if self.key not in fields:
            msg = f"the key {self.key!r} is no field read from a column"
            raise LayoutError(msg)
        if self.section_field and self.section_field not in fields:
            msg = f"the section field {self.section_field!r} is no field of the row read from its cells"
            raise LayoutError(msg)
        _check_blank_rows(format, "a Found drops a table's empty rows itself")

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table below the row naming the key field, a column per field (or per cell, *open*)."""
        columns, by_word, key_words = self._words(read)
        if isinstance(grid, Lines):
            table, widths = Table(grid.cells, grid.numbers), grid.widths
        else:
            table = Table(grid.text, grid.numbers, grid.kinds, grid.floats, grid.moments)
            widths = pl.repeat(grid.text.width, grid.height, dtype=pl.Int64, eager=True)
        at, names = self._header(table, widths, by_word, key_words, read)
        below, widths = _sliced(table, at + 1), widths.slice(at + 1)
        keep, sections = self._kept(below.cells)
        self._check_rows(below, widths, keep, names)
        rows = below.with_frames(
            [None if f is None else f.filter(keep) for f in below.frames()], below.numbers.filter(keep)
        )
        placed = {name: below.cells.columns[place] for place, name in enumerate(names) if name is not None}
        labels = list(placed) if self.open else [column.label for column in columns]
        laid = _laid_out(rows, {column: label for label, column in placed.items()}, labels)
        if not self.section:
            return laid
        # The section's text is the stage's, not a cell's: typed as text, whatever a sheet's kinds.
        label = read.columns[self.section_field].label
        frames = [
            None
            if f is None
            else f.with_columns(sections.filter(keep).alias(label) if place == 0 else pl.lit(None, dtype).alias(label))
            for place, (f, dtype) in enumerate(zip(laid.frames(), _LACKED, strict=True))
        ]
        return dataclasses.replace(laid.with_frames(frames, laid.numbers), written=laid.written | {label})

    def _words(self, read: ReadContext) -> tuple[list[Column], dict[str, str], set[str]]:
        """Return the columns a header may name, the label each word names, and the key field's words."""
        key = read.columns[self.key]  # a field of the row's, as the reader checks when it is built
        columns = [c for c in read.columns.values() if c.field not in read.stated and c.field != self.section_field]
        words = [
            (word, column.label) for column in columns for word in (column.label.partition(_NUL)[0], *column.aliases)
        ]
        if len(by_word := dict(words)) != len(words):
            msg = f"two fields share a label: {sorted(word for word, _ in words)}"
            raise LayoutError(msg)
        return columns, by_word, {key.label, *key.aliases}

    def _header(
        self, table: Table, widths: pl.Series, by_word: Mapping[str, str], key_words: Collection[str], read: ReadContext
    ) -> tuple[int, list[str | None]]:
        """Return the header's place, the first row naming the key field, and the column each of its cells names."""
        heading = self.heading or (lambda cell: cell)
        fold = (lambda cell: heading(cell.strip())) if self.strip else heading
        rows = enumerate(table.cells.iter_rows())
        at = next((n for n, row in rows if set(key_words) & {fold(cell) for cell in row if cell is not None}), None)
        if at is None:
            msg = f"the file has no header naming {self.key}: it is not a {getattr(read.row, '__name__', 'row')} file"
            raise UnknownLayoutError(msg)
        # The header is as wide as its row: a line's own cells, a sheet's every column.
        cells: list[str] = [cell or "" for cell in table.cells.row(at)[: int(widths[at])]]
        names: list[str | None] = [
            (cell.strip() if self.open else by_word.get(fold(cell))) if cell.strip() else None for cell in cells
        ]
        row = int(table.numbers[at])
        if unknown := [cell for cell, name in zip(cells, names, strict=True) if cell.strip() and name is None]:
            msg = f"the header names columns the row does not declare: {unknown}"
            raise UnknownLayoutError(msg, row=row)
        if len(named := [name for name in names if name is not None]) != len(set(named)):
            msg = f"the header names one field twice: {cells}"
            raise UnknownLayoutError(msg, row=row)
        return at, names

    def _kept(self, cells: pl.DataFrame) -> tuple[pl.Series, pl.Series]:
        """Return which rows are the table's (no blank or rule, no section's), and each row's section."""
        # A grid with a header has a column, so a row has cells to join.
        bare = cells.select(pl.concat_str(pl.all().fill_null(""), separator="").str.strip_chars(" -") == "").to_series()
        if not self.section:
            return ~bare, pl.repeat(None, cells.height, dtype=pl.String, eager=True)
        lead, rest = pl.col(cells.columns[0]), cells.columns[1:]
        alone = (
            pl.concat_str(pl.col(rest).fill_null(""), separator="").str.strip_chars() == "" if rest else pl.lit(1) == 1
        )
        heads = cells.select(lead.str.starts_with(self.section).fill_null(value=False) & alone).to_series() & ~bare
        # Each row's section: the text of the last section row above it.
        text = lead.str.strip_prefix(self.section).str.strip_chars()
        sections = cells.select(pl.when(heads).then(text)).to_series().fill_null(strategy="forward")
        return ~(bare | heads), sections

    def _check_rows(self, below: Table, widths: pl.Series, keep: pl.Series, names: Sequence[str | None]) -> None:
        """Refuse a row narrower than the header, or holding a value past it or under no label of *names*."""
        cells, numbers, width = below.cells, below.numbers, len(names)
        if (short := (keep & (widths < width)).arg_true()).len():
            place = int(short[0])
            row = int(numbers[place])
            shown = _written(cells, widths, place)
            msg = f"row {row} has {_count(int(widths[place]), 'cell')}, not the header's {width}: {shown}"
            raise RaggedRowError(msg, row=row)
        unnamed = [] if self.open else [cells.columns[place] for place, name in enumerate(names) if name is None]
        under = [pl.col(column) for column in unnamed]
        # An unnamed first column of whole numbers holds the export's row numbers (2013's BDC file), and is no data.
        if self.numbered_rows and names and names[0] is None and unnamed and unnamed[0] == cells.columns[0]:
            first = pl.col(cells.columns[0])
            under[0] = pl.when(~first.str.strip_chars().str.contains(r"^\d+$").fill_null(value=False)).then(first)
        checked = [*under, *(pl.col(column) for column in cells.columns[width:])]
        if not checked:
            return
        held = cells.select(pl.any_horizontal(c.str.strip_chars().fill_null("") != "" for c in checked)).to_series()
        if (wrong := (keep & held).arg_true()).len():
            place = int(wrong[0])
            row = int(numbers[place])
            msg = f"row {row} holds a value under no label: {_written(cells, widths, place)}"
            raise ReadError(msg, row=row)


def _written(cells: pl.DataFrame, widths: pl.Series, place: int) -> list[str]:
    """Return row *place*'s cells as written, to its width, an empty one ``""``."""
    return [cell or "" for cell in cells.row(place)[: int(widths[place])]]


def _columns(table: Table, names: Sequence[str]) -> Table:
    """Return *table*'s columns *names*, in every frame."""
    return table.with_frames([None if f is None else f.select(names) for f in table.frames()], table.numbers)


def _sliced(table: Table, at: int, length: int | None = None) -> Table:
    """Return *table*'s rows from *at*, *length* of them (``None``: to its end), in every frame."""
    frames = [None if f is None else f.slice(at, length) for f in table.frames()]
    return table.with_frames(frames, table.numbers.slice(at, length))


def _laid_empty(read: ReadContext) -> Table:
    """Return a table of no rows under the struct's labels, but those a stage states: a grid that holds no table."""
    labels = [column.label for column in read.columns.values() if column.field not in read.stated]
    return Table(pl.DataFrame(schema=dict.fromkeys(labels, pl.String)), pl.Series("number", [], pl.Int64))


# --- Shapes ---


@dataclasses.dataclass(frozen=True, kw_only=True)
class Long:
    """A wide table read long: a row per cell under a key's header, the struct's last fields its keys and value.

    The fields before them are the record's, their columns leading the header (by their labels, a header over several
    rows by its last line), or found by label anywhere in it (*scattered*: an empty label is the first column's); a
    field of *beside* stands among the keys, found by its label wherever it is, and is ``None`` where the header has
    none. Every other header fullmatches *keys*: *key* gives the key's text from the match (its whole text by
    default), or, for a header naming several keys (``market_value_residence_2003``), *key_count* fields before the
    value each take the text of the group named for it (an empty one no text, where the field admits none). A heading
    with no text heads a spacer, a column holding nothing, where *spacers* is set; no two headings give one key, and
    none is written twice, unless *repeats*: then a key field no group names is its heading's place among the keys,
    from 1. An empty value cell, blank or one of the reader's words for no value, is a row whose value is ``None``
    (*empty_cells* ``"keep"``), or no row (``"drop"``). Rows come record by record, a record's keys in header order,
    or key by key (*by_key*: a series' rows together, in the table's order). The reader's ``empty`` judges the wide
    table: a header and no rows is a table of none, and rows whose every value is dropped are an answer of no rows. A
    sheet's cells keep their kinds. A ``Numbered`` field, which no cell holds, is no record field, key or
    value, wherever it stands: each long row takes the number of the row it is read from.
    """

    keys: re.Pattern[str] = dataclasses.field(kw_only=False)
    key: Callable[[re.Match[str]], str | None] = operator.itemgetter(0)
    key_count: int = 1
    empty_cells: typing.Literal["keep", "drop"] = "keep"
    spacers: bool = False
    scattered: bool = False
    beside: Collection[str] = ()
    repeats: bool = False
    by_key: bool = False

    def __post_init__(self) -> None:
        _freeze(self)
        if self.key_count < 1:
            msg = f"a long table's header names at least one key, not {self.key_count}"
            raise LayoutError(msg)
        if self.empty_cells not in ("keep", "drop"):
            msg = f"an empty value cell is kept or dropped, not {self.empty_cells!r}"
            raise LayoutError(msg)

    def check(self, columns: Sequence[Column], table: TableFinder) -> None:
        """Raise ``LayoutError`` for a *beside* field no record field is, or key fields no group of *keys* names."""
        del table
        fields = list(columns[:-1])
        keys, record = fields[len(fields) - self.key_count :], fields[: len(fields) - self.key_count]
        if stray := set(self.beside) - {column.field for column in record}:
            msg = f"beside names {sorted(stray)}, which are no record fields of the long row"
            raise LayoutError(msg)
        if (
            self.key_count > 1
            and not self.repeats
            and (unnamed := [key.field for key in keys if key.field not in self.keys.groupindex])
        ):
            msg = f"the key fields {unnamed} are named by no group of {self.keys.pattern!r}, and no heading repeats"
            raise LayoutError(msg)

    def shape(self, table: Table, columns: Sequence[Column], read: ReadContext) -> Table:
        """Return *table* read long, under the record's labels and the key and value fields' labels."""
        *fields, value_column = columns[: len(columns)]
        key_columns, fields = fields[len(fields) - self.key_count :], fields[: len(fields) - self.key_count]
        fields = [column for column in fields if column.field not in read.stated]
        record = [column for column in fields if column.field not in self.beside]
        names = table.cells.columns
        header = [name.partition(_NUL)[0] for name in names]
        tails = [heading.rpartition(_UNIT)[2] for heading in header]
        places = self._record_places(header, tails, record)
        besides: dict[str, str] = {}
        for column in (column for column in fields if column.field in self.beside):
            found = [names[at] for at, tail in enumerate(tails) if tail == column.label and at not in places]
            if len(found) > 1:
                msg = f"the header {header!r} has {len(found)} {column.label!r} columns, not one"
                raise UnknownLayoutError(msg)
            if found:
                besides[column.label] = found[0]
        taken = {*(names[at] for at in places), *besides.values()}
        rest = [at for at, name in enumerate(names) if name not in taken]
        spacers = [names[at] for at in rest if self.spacers and not tails[at]]
        keyed = [at for at in rest if names[at] not in spacers]
        named = _ungrouped(header, tails, places) if self.key_count > 1 else header
        if stray_keys := [named[at] for at in keyed if not self.keys.fullmatch(named[at])]:
            msg = f"the header's columns {stray_keys!r} are not keys, which match {self.keys.pattern!r}"
            raise UnknownLayoutError(msg)
        headings = [named[at] for at in keyed]
        if not self.repeats and len(set(headings)) != len(headings):
            msg = f"the header names a key twice: {headings!r}"
            raise UnknownLayoutError(msg)
        texts = self._key_texts(headings, key_columns, read)
        if len(set(texts)) != len(texts):
            shown = [text[0] for text in texts] if self.key_count == 1 else [list(text) for text in texts]
            msg = f"the header names a key twice: its headings {headings!r} name the keys {shown!r}"
            raise UnknownLayoutError(msg)
        if spacers and (held := table.cells.select(pl.any_horizontal(pl.col(spacers).is_not_null())).to_series()).any():
            row = int(table.numbers[int(held.arg_true()[0])])
            msg = f"a column with no heading holds a cell: row {row}"
            raise ReadError(msg, row=row)
        return self._long(
            table,
            record=[(names[at], column.label) for at, column in places.items()],
            besides=besides,
            fields=fields,
            keyed=[names[at] for at in keyed],
            texts=texts,
            keys=key_columns,
            value=value_column,
            nulls=read.null_values,
        )

    def _record_places(
        self, header: Sequence[str], tails: Sequence[str], record: Sequence[Column]
    ) -> dict[int, Column]:
        """Return the record's columns by their place in the header: leading it, or found anywhere (*scattered*)."""
        labels = [column.label for column in record]
        if not self.scattered:
            if (opening := list(tails[: len(labels)])) != labels:
                msg = f"the header opens {opening!r}, not the record's {labels!r}"
                raise UnknownLayoutError(msg)
            return dict(enumerate(record))
        places = {}
        for column in record:
            # An empty label is the first column's, under an empty cell: a spacer's is empty too.
            found = [at for at, tail in enumerate(tails) if tail == column.label and (column.label or at == 0)]
            if len(found) != 1:
                msg = f"the header {list(header)!r} has no one {column.label!r} column"
                raise UnknownLayoutError(msg)
            places[found[0]] = column
        return dict(sorted(places.items()))

    def _key_texts(
        self, headings: Sequence[str], keys: Sequence[Column], read: ReadContext
    ) -> list[tuple[str | None, ...]]:
        """Return each heading's key texts, one per key field; a required key that one names none of raises."""
        matches = [typing.cast("re.Match[str]", self.keys.fullmatch(heading)) for heading in headings]
        texts: list[tuple[str | None, ...]]
        if self.key_count == 1:
            texts = [(self.key(match),) for match in matches]
        else:
            texts = [
                tuple((match[key.field] or None) if key.field in self.keys.groupindex else str(place) for key in keys)
                for place, match in enumerate(matches, 1)
            ]
        for at, key in enumerate(keys):
            if key.field in read.required and (
                empty := [h for h, t in zip(headings, texts, strict=True) if t[at] is None]
            ):
                msg = f"the headers {empty!r} name no {key.field}, which every row holds"
                raise UnknownLayoutError(msg)
        return texts

    def _long(  # noqa: PLR0913 (the table and how its columns lay out)
        self,
        table: Table,
        *,
        record: Sequence[tuple[str, str]],
        besides: Mapping[str, str],
        fields: Sequence[Column],
        keyed: Sequence[str],
        texts: Sequence[tuple[str | None, ...]],
        keys: Sequence[Column],
        value: Column,
        nulls: Collection[str],
    ) -> Table:
        """Return *table*'s cells under the *keyed* columns read long, a row per cell, record by record.

        A value cell blank or one of *nulls*, the reader's words for no value, is empty.
        """
        by_label = {label: name for name, label in record} | dict(besides)
        lacked = (pl.String, pl.String, pl.Float64, pl.Datetime("us"))
        # Long row i is record row i // width's key i % width (key by key: key i // height's row i % height). Each
        # column gathers the wide one by it: no unpivot, nor a second pass to put its rows in record order, and no
        # column of the long table's own beside the struct's, so no heading can be one.
        height, width = table.cells.height, len(keyed)
        at = pl.int_range(height * width, eager=True)
        rows, of = (at % height, at // height) if self.by_key else (at // width, at % width)

        def long(
            frame: pl.DataFrame | None, kind: pl.DataType | type[pl.DataType], *, text: bool
        ) -> pl.DataFrame | None:
            if frame is None:
                return None
            if keyed:
                return stacked(frame, kind, text=text)
            # No key, so no long row: the columns alone, of the record's kinds. Every column of the wide table is taken
            # by its name as written (frame[name]), so a heading polars reads as a pattern (`*`, `^a$`) is a heading.
            empty = [
                (frame[by_label[column.label]].clear() if column.label in by_label else pl.Series(dtype=kind))
                for column in fields
            ]
            empty.extend(pl.Series(dtype=pl.String if text else kind) for _ in keys)
            empty.append(pl.Series(dtype=kind))
            labels = [*(column.label for column in fields), *(key.label for key in keys), value.label]
            return pl.select(pl.lit(series).alias(label) for series, label in zip(empty, labels, strict=True))

        def stacked(frame: pl.DataFrame, kind: pl.DataType | type[pl.DataType], *, text: bool) -> pl.DataFrame:
            # Key by key in one chunk (a gather from many costs some three times one from one), in the keyed columns'
            # supertype, as unpivot wrote them: a format's typed columns (a Derived one's) may be of several types.
            stacked_values = [frame[name].alias(value.label).to_frame() for name in keyed]
            values = pl.lit(pl.concat(stacked_values, how="vertical_relaxed", rechunk=True)[value.label])
            columns = []
            for column in fields:
                name = by_label.get(column.label)
                cells = pl.lit(frame[name]).gather(pl.lit(rows)) if name is not None else pl.lit(None, kind)
                columns.append(cells.alias(column.label))
            for place, key in enumerate(keys):
                named = pl.Series([text_of[place] for text_of in texts], dtype=pl.String)
                columns.append((pl.lit(named).gather(pl.lit(of)) if text else pl.lit(None, kind)).alias(key.label))
            columns.append((values if self.by_key else values.gather(pl.lit(of * height + rows))).alias(value.label))
            return pl.select(columns)  # the columns gathered in parallel

        frames = [
            long(frame, kind, text=at in (0, 1))
            for at, (frame, kind) in enumerate(zip(table.frames(), lacked, strict=True))
        ]
        cells = typing.cast("pl.DataFrame", frames[0])
        if frames[1] is not None:  # a key is text, whatever kind its column's cells are
            frames[1] = frames[1].with_columns(pl.lit("text").alias(key.label) for key in keys)
        if self.empty_cells == "drop":  # a word for no value as written, as Cut reads one
            text = cells[value.label]
            keep = (text.str.strip_chars().fill_null("") != "") & ~text.is_in(list(nulls))
            frames = [None if f is None else f.filter(keep) for f in frames]
            rows = rows.filter(keep) if keyed else rows
        numbers = table.numbers.gather(rows) if keyed else table.numbers.clear()
        table = dataclasses.replace(table, written=frozenset(key.label for key in keys))
        return table.with_frames(frames, numbers)


def _ungrouped(header: Sequence[str], tails: Sequence[str], records: Collection[int]) -> list[str]:
    """Return *header*, a column a record column's heading heads by stacking alone read as its own label alone.

    ``Cut(above=...)`` stacks a heading over the columns right of it with none of their own, so one over a record column
    (a link, a title) heads the key columns after it that have no heading of their own: they have no group, as 7.x's
    ``GroupedSheet`` read them, so a pattern of a key's group refuses each, where the record's heading was its group.
    """
    # shortcut: a key's own heading written as the record column's heading, right of it, reads as stacked over it, as
    # the joined header keeps no mark of whose cell it is; Cut would have to mark a stacked cell to tell the two apart.
    named, carried = list(header), None
    for at, heading in enumerate(header):
        heads = heading.rpartition(_UNIT)[0]
        if at in records:
            carried = heads
        elif heads == carried:
            named[at] = tails[at]
        else:
            carried = None
    return named


@dataclasses.dataclass(frozen=True, kw_only=True)
class Observations:
    """Observations whose value hangs on their status: a number under *normal*, one of *absent* (no value) otherwise.

    The table's columns are named by *value* and *status*; an observation's period is its field's to read, as any
    field's is (a date by its ``Format``, ``%q`` a quarter's number). A status not one of *statuses*, a value under
    *normal* not fullmatching *number*, or one under any other status not one of *absent*, raises ``ReadError`` naming
    the observation, its row and its column. Each value under another status becomes no value. polars' regex engine
    fullmatches *number*, so it is one that engine reads (no look-around), its flags among ``IGNORECASE``,
    ``MULTILINE``, ``DOTALL`` and ``VERBOSE``, as :class:`Keyed`'s are; another raises ``LayoutError`` when built.
    """

    statuses: Collection[str]
    absent: Collection[str]
    normal: str = "A"
    number: re.Pattern[str] = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
    value: str = "obs_value"
    status: str = "obs_status"

    def __post_init__(self) -> None:
        _freeze(self)
        _check_settings(self)  # its pattern, before polars reads it
        _polars_regex(self.number, "number")

    def check(self, columns: Sequence[Column], table: TableFinder) -> None:
        """Raise ``LayoutError`` for a struct whose columns' labels name no *value* or *status*."""
        del table
        labels = {column.label for column in columns}
        if missing := [name for name in (self.value, self.status) if name not in labels]:
            msg = f"Observations reads the columns {missing}, which no field of the row labels"
            raise LayoutError(msg)

    def shape(self, table: Table, columns: Sequence[Column], read: ReadContext) -> Table:
        """Return *table* checked, each value under another status no value."""
        del columns
        cells = table.cells
        status, value = cs.by_name(self.status), cs.by_name(self.value)  # by name as written, not as patterns
        normal = status == self.normal
        number = _polars_regex(self.number, "number")
        checks = (
            (~status.is_in(list(self.statuses)), "has no status of its code list", self.status),
            (normal & ~value.str.contains(f"^(?:{number})$"), "is not a number", self.value),
            (~normal & ~value.is_in(list(self.absent)), "is not the format's no-value marker", self.value),
        )
        wrong = cells.select(condition.alias(str(at)) for at, (condition, _, _) in enumerate(checks))  # in one pass
        for (_, what, label), refused in zip(checks, wrong.iter_columns(), strict=True):
            if refused.any():
                place = int(refused.arg_true()[0])
                row = int(table.numbers[place])
                observation = cells.row(place, named=True)
                msg = f"the observation {observation} in {read.member or 'the body'} {what}: row {row}"
                raise ReadError(msg, row=row, label=label)
        return Table(cells.with_columns(pl.when(normal).then(value).alias(self.value)), table.numbers)


# --- Cleaners ---


@dataclasses.dataclass(frozen=True)
class Padded:
    """Cells padded with spaces (``"ABC  "``), stripped of them before they are typed."""

    def clean(self, cells: pl.Series, column: Column) -> pl.Series:
        """Return *cells* stripped of spaces."""
        del column
        return cells.str.strip_chars(" ")


@dataclasses.dataclass(frozen=True)
class Thousands:
    """Numbers written with thousands separators (``1,782,319``), each read as its number.

    A number field's cell grouped so loses its commas; one holding a comma otherwise (``12,34``) keeps it, and so is
    refused as no number, naming its row. Text fields are left as written.
    """

    def clean(self, cells: pl.Series, column: Column) -> pl.Series:
        """Return a number *column*'s *cells*, each grouped in thousands without its commas."""
        if column.scalar not in {int, float}:
            return cells
        grouped = cells.str.contains(_THOUSANDS)
        return pl.select(
            pl.when(grouped).then(cells.str.replace_all(",", "", literal=True)).otherwise(cells)
        ).to_series()
