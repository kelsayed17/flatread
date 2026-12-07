"""The values a read passes from stage to stage, and the protocols a stage implements.

A body goes through a reader's stages in one order: its *source* opens it as a stream (a zip's member, read as it
inflates), its *format* reads the stream into a grid, its *table* stage finds the table in the grid (a :class:`Table`:
the header's labels over the rows), its *shape* reshapes the table (a wide table read long), and its *cells* cleaners
clean each column's text. The reader's engine then types the table by its row struct, one way for every format, and
checks it. Each stage is a value: a frozen object a reader is built from, sharing no state with a read. What one read
learns as it goes (the trailer's match, the member it opened) it notes on its :class:`ReadContext`.

A grid is of one of two kinds. A :class:`Lines` grid is a text file's: each row a line of its own width, every cell
text. A :class:`Cells` grid is a sheet's or a document's: rectangular, each row as wide as the grid, and each cell of a
kind (text, a number, a boolean, a moment) its format knows, with its native value beside its text.
"""

import contextlib
import dataclasses
import importlib.util
import inspect
import re
import types
import typing
from collections.abc import Collection, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet

import msgspec
import polars as pl

from flatread._columns import Column, _count, _exported
from flatread.errors import LayoutError

if typing.TYPE_CHECKING:
    from _typeshed import DataclassInstance
    from scrapling.parser import Selector

    from flatread._stages import Layout as _Layout

#: A PDF's layout (:class:`flatread.Layout`): an alias, as the module that defines it builds on this one.
type Layout = _Layout
#: An element of a parsed page, scrapling's ``Selector``: an alias, so a signature that names one loads no HTML parser.
type Element = Selector

__all__ = [
    "Cells",
    "Cleaner",
    "Element",
    "Grid",
    "HeaderRule",
    "Kind",
    "Lines",
    "Parser",
    "PdfLine",
    "ReadContext",
    "Records",
    "Shaper",
    "Source",
    "Stages",
    "Stream",
    "Table",
    "TableFinder",
]


class PdfLine(typing.NamedTuple):
    """One line of a page's text layer: its page, its top, and each of its characters with the x it starts at."""

    #: The page's number, from 0.
    page: int
    #: The top of the line's tallest glyph, in points up from the page's foot.
    top: float
    #: Each character and the x its glyph starts at; a space the grouper inserts between words sits at the x of the
    #: character before it.
    chars: tuple[tuple[float, str], ...]

    @property
    def text(self) -> str:
        """The line's characters, as the page draws them."""
        return "".join(c for _, c in self.chars)

    @property
    def words(self) -> str:
        """The line's words, each run of whitespace one space."""
        return " ".join(self.text.split())


#: A cell's kind in a :class:`Cells` grid: what its format stored, not what its text looks like.
type Kind = typing.Literal["text", "number", "bool", "moment"]
#: The kinds as a sheet's grid holds them: an Enum of the :data:`Kind` values, a byte a cell, compared as their text.
_KIND: typing.Final = pl.Enum(typing.get_args(Kind.__value__))


class Stream(typing.Protocol):
    """Bytes read in pieces: a file, a ``BytesIO``, a zip member inflating."""

    def read(self, size: int = -1, /) -> bytes:
        """Return up to *size* more bytes (all of the rest for ``-1``); ``b""`` at the end."""
        ...


@dataclasses.dataclass(frozen=True)
class Lines:
    """A text file's rows, as its format reads them: each line's cells, of the line's own width, every one text.

    *cells* is a String frame, its columns ``0``, ``1``, ... and a row narrower than the widest padded with nulls;
    *widths* is each row's own number of cells, *raw* each row's text as the file writes it (a CSV's line), and
    *numbers* each row's number in the file, which an error names it by. A blank line is a row of no raw text (a
    delimited file's of one empty cell, a fixed-width file's of none), but to a ``Report``, whose blank line is one of
    whitespace alone; *blank_rows* is what one inside a table is, as :class:`Cells`' says of an empty row (its
    format's: ``Csv(blank_rows=...)``): ``"refuse"``, raised; ``"drop"``, no row; ``"keep"``, a row of no values.
    *separator* is the character its format split each line's cells at (a CSV's; ``None`` for a grid laid out
    otherwise, a fixed-width file's), which joins a wide line's surplus cells back into a ``Spilled`` field: a finder
    of one's own that builds a grid of its lines keeps its format's, and its *blank_rows*
    (``dataclasses.replace(grid, ...)``).
    """

    cells: pl.DataFrame
    widths: pl.Series
    raw: pl.Series
    numbers: pl.Series
    separator: str | None = None
    blank_rows: typing.Literal["refuse", "drop", "keep"] = "refuse"

    @property
    def height(self) -> int:
        """The number of rows."""
        return self.cells.height

    def slice(self, start: int, end: int | None = None) -> Lines:
        """Return the rows from *start* up to *end* (Python's slice, the last row ``-1``)."""
        at, length = _span(self.height, start, end)
        return dataclasses.replace(
            self,
            cells=self.cells.slice(at, length),
            widths=self.widths.slice(at, length),
            raw=self.raw.slice(at, length),
            numbers=self.numbers.slice(at, length),
        )


@dataclasses.dataclass(frozen=True)
class Cells:
    """A sheet's or a document's rows: a rectangle of cells, each of a kind its format stored, beside its text.

    *text* is a String frame of every cell's text (a number with every digit it holds), its columns ``0``, ``1``, ...;
    *kinds* the same shape, each cell's :data:`Kind` (a sheet's an Enum of them, a byte a cell), null where the cell
    holds no value: an empty one, or a sheet's of spaces alone, which keeps its text for an ``AsWritten()`` field, a
    row's rules reading it as empty; or ``None`` where every cell is text (a document's records). *floats* is a number
    cell's value and *moments* a moment cell's, null elsewhere. *raw* is each row's text, its cells joined by tabs up to
    its last filled one (what a title matches), *numbers* each row's number in the file. A format that knows its
    table's labels (a document's records, an SDMX message's attributes) names them as *header*: then every row is a
    row. *blank_rows* is what an empty row inside a table is, which a finder that reads a table's rows to its end holds
    it to: ``"refuse"``, raised; ``"drop"``, no row; ``"keep"``, a row of no values (``Sheet(blank_rows=...)``).
    """

    text: pl.DataFrame
    raw: pl.Series
    numbers: pl.Series
    kinds: pl.DataFrame | None = None
    floats: pl.DataFrame | None = None
    moments: pl.DataFrame | None = None
    header: Sequence[str] | None = None
    blank_rows: typing.Literal["refuse", "drop", "keep"] = "refuse"

    @property
    def height(self) -> int:
        """The number of rows."""
        return self.text.height

    def slice(self, start: int, end: int | None = None) -> Cells:
        """Return the rows from *start* up to *end* (Python's slice, the last row ``-1``)."""
        at, length = _span(self.height, start, end)
        return dataclasses.replace(
            self,
            text=self.text.slice(at, length),
            raw=self.raw.slice(at, length),
            numbers=self.numbers.slice(at, length),
            kinds=None if self.kinds is None else self.kinds.slice(at, length),
            floats=None if self.floats is None else self.floats.slice(at, length),
            moments=None if self.moments is None else self.moments.slice(at, length),
        )


type Grid = Lines | Cells


def _span(height: int, start: int, end: int | None) -> tuple[int, int]:
    """Return where Python's slice of *height* rows from *start* up to *end* starts, and how many rows it holds."""
    at, stop, _ = slice(start, end).indices(height)
    return at, max(stop - at, 0)


@dataclasses.dataclass(frozen=True)
class Table:
    """A file's table: its cells' text under its header's labels, each row's number, and its cells' kinds if known.

    *kinds*, *floats* and *moments* are a :class:`Cells` grid's, their columns named as *cells*' are: ``None`` for a
    table of text alone. *written* are the labels of columns a stage wrote as text in a table of kinds (a long table's
    keys, from its header), typed by the rules for text, whatever their kinds. Its frames agree, each of *cells*'
    columns, in order, and rows, as many as *numbers* has (but a table of no columns, which polars holds as no rows): a
    table built otherwise raises ``LayoutError``, so a stage renames or picks a table's columns in every frame, by
    :meth:`renamed` and :meth:`selected`.
    """

    cells: pl.DataFrame
    numbers: pl.Series
    kinds: pl.DataFrame | None = None
    floats: pl.DataFrame | None = None
    moments: pl.DataFrame | None = None
    written: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        labels, rows = self.cells.columns, _count(self.cells.height, "row")
        for name, frame in zip(("kinds", "floats", "moments"), self.frames()[1:], strict=True):
            if frame is not None and frame.columns != labels:
                msg = (
                    f"the table's {name} are columns {frame.columns}, where its cells are {labels}: a stage renames or"
                    " selects a table's columns in every frame, by its renamed() or selected()"
                )
                raise LayoutError(msg)
            if frame is not None and frame.height != self.cells.height:
                msg = f"the table's {name} are {_count(frame.height, 'row')}, where its cells are {rows}"
                raise LayoutError(msg)
        if self.cells.width and self.numbers.len() != self.cells.height:  # a frame of no columns holds no rows
            msg = f"the table's numbers are {self.numbers.len()}, where its cells are {rows}"
            raise LayoutError(msg)

    def frames(self) -> list[pl.DataFrame | None]:
        """Return the table's frames, all of one shape: its text, kinds, floats and moments."""
        return [self.cells, self.kinds, self.floats, self.moments]

    def renamed(self, names: Mapping[str, str]) -> Table:
        """Return the table, each column *names* holds renamed to its value in every frame, a written one's too."""
        frames = [None if frame is None else frame.rename(dict(names)) for frame in self.frames()]
        written = frozenset(names.get(label, label) for label in self.written)
        return dataclasses.replace(self.with_frames(frames, self.numbers), written=written)

    def selected(self, labels: Sequence[str]) -> Table:
        """Return the table's columns *labels*, in that order, in every frame."""
        return self.with_frames([None if f is None else f.select(labels) for f in self.frames()], self.numbers)

    def with_frames(self, frames: Sequence[pl.DataFrame | None], numbers: pl.Series) -> Table:
        """Return a table of *frames*, as :meth:`frames` orders them, and *numbers*."""
        cells, kinds, floats, moments = frames
        assert cells is not None  # noqa: S101 (a table always has its text)
        return Table(cells, numbers, kinds, floats, moments, self.written & set(cells.columns))


@dataclasses.dataclass
class ReadContext:
    """What one read of one body has learned so far, for the stages after the one that learned it.

    A reader makes one per read, so a stage never keeps a read's state on itself and one reader serves every thread.
    *stated* holds the text of the fields a stage reads once for every row (a trailer's stamp), by field, and
    *stated_at* where each was stated, which an error of its value names: the row of the file it was read from (a
    trailer's, a title's), or what states it where no row does (``"the given values"``, ``"the part's name"``). It is
    the one place a stage of one's own records a value's origin; one it records none for is ``"the stated values"``.
    *cells* holds the stated fields one sheet cell states (a ``Cell``'s), each a table of that cell alone, its kind
    kept, typed as a cell of its column would be. *matches* holds the regex matches a stage found
    (``matches["trailer"]``); *member* the name of the zip member opened, if one was.
    *columns* are the row struct's columns its cells hold, by field, and *row* the struct: a format with no header (a
    document's records, an SDMX message's attributes) lays its cells out by them. A ``Numbered`` field holds no cell,
    nor does one a stage states for every row as the reader was built to (a finder's groups, a given value, a part's
    name's), so neither is one of them: the engine fills it, and every stage reads the struct as if it lacked the
    field. *required* are the fields of *columns* that hold a value on every row (none admits ``None`` or has a
    default), whose column every header names; *null_values* the reader's words for no value, which a stage that
    tells an empty cell (a grid's cut) reads as one; *empty* whether a table of no rows is an answer, as the reader was
    built; *spilled* the field marked ``Spilled()``, if one is, whose column holds the surplus cells of a line wider
    than its header.
    """

    body: bytes
    stated: dict[str, str | None] = dataclasses.field(default_factory=dict)
    stated_at: dict[str, int | str] = dataclasses.field(default_factory=dict)
    cells: dict[str, Table] = dataclasses.field(default_factory=dict)
    matches: dict[str, re.Match[str]] = dataclasses.field(default_factory=dict)
    member: str | None = None
    columns: Mapping[str, Column] = dataclasses.field(default_factory=dict)
    row: type | None = None
    required: frozenset[str] = frozenset()
    null_values: frozenset[str] = frozenset()
    empty: bool = False
    spilled: str | None = None


class Source(typing.Protocol):
    """Opens a body as the stream of the file its format reads: a zip's member, read as it inflates.

    A source that reads a body part by part (``Zip(every=True)``: a file a day) also defines ``every``, true;
    ``stated``, the fields its parts' names state (a pattern's named groups); and ``each(body)``, which returns each
    part's match (its name the matched string) and a context manager opening its stream, in order, as any iterable: one
    with a ``close`` (a generator) the reader closes once it is done with it. The reader then reads each part as a file
    of its own, states the match's named groups on its rows, and concatenates the typed parts; a body of no parts raises
    ``EmptyBodyError``, unless the reader takes a table of none (``empty=True``), which reads it as no rows. The reader
    reads each of these by ``getattr``: a source that lacks ``every`` opens one stream. A source may define
    ``check(columns, stages)``, as every kind of stage may (:class:`Stages`); one over another (``Transcoded``,
    ``Zip(source=...)``) hands it on.
    """

    def open(self, body: bytes, read: ReadContext) -> contextlib.AbstractContextManager[Stream]:
        """Return the file in *body*, open as a stream, noting on *read* what it opened; or raise ``ReadError``."""
        ...


class Parser(typing.Protocol):
    """Reads a file into its grid: a format (``Csv``, ``Sheet``), what a reader's *format* takes.

    The reader reads these members off a format by ``getattr``, where it has them (a flag it lacks is false):

    * ``exact``: the format writes each cell exactly as its value (a CSV's), so the engine trims no number cell and
      takes no text of spaces for no value;
    * ``moments``: it stores date and time cells (a sheet's), so a date-and-time or time field may name no ``Format``;
    * ``decodes``: it decodes its own bytes, in the encoding its file declares (an XML document's), so its reader takes
      no ``Transcoded`` source;
    * ``links``: it reads a cell's link, so a field may be a ``Link``;
    * ``blank_rows``: what a blank row inside the table is (``"refuse"``, ``"drop"`` or ``"keep"``), which its grid
      carries for the finder: ``Cut``, ``Found`` and ``Noted``, which decide their blank rows themselves, refuse a
      format whose rule is another than ``"refuse"`` when the reader is built;
    * ``check(columns, stages)``: the reader calls it when it is built, to raise ``LayoutError`` for a struct or stages
      the format could never read (``Fixed``'s spans, its ``Headerless`` fields); *columns* are the struct's but a
      ``Numbered`` field's and those a part's name states, *stages* the reader's (:class:`Stages`);
    * ``every``, ``stated`` and ``each(data)``: a format that reads a file part by part (``Sheet(every=True)``), as a
      source does, ``each`` returning each part's match and the format that reads that part alone;
    * ``typed(grid, dtypes, null_values)``, a ``Sheet``'s alone (a subclass's too): where the reader reads a header in
      row 1 and its rows, each field plain, it reads the table this returns of the *grid* the format read, each column
      already of its label's dtype in *dtypes*, *null_values* the reader's words for no value; ``None`` leaves the grid
      to the finder and the engine.
    """

    def grid(self, stream: Stream, read: ReadContext) -> Grid:
        """Return the file's rows, read from *stream*, or raise ``ReadError``."""
        ...


class Records(typing.Protocol):
    """Reads a document's records out of its lines of text (a PDF's), each record its cells by field.

    A records stage may define ``check(columns, stages)``, which its ``Pdf`` hands on, as a format's (:class:`Parser`).
    """

    def records(
        self, lines: Sequence[PdfLine], layout: Layout | None, read: ReadContext
    ) -> Sequence[Mapping[str, str | None]]:
        """Return each record's text cells by field name (a field it lacks is no value), or raise ``ReadError``."""
        ...


class TableFinder(typing.Protocol):
    """Finds a file's table in its grid: where its header is, where its rows start and end, what it states.

    Beside ``find``, ``stated`` and ``vouches``, the reader reads these members off a finder by ``getattr``, where it
    has them (a flag it lacks is false):

    * ``header``: the header rule it reads its header by (a :class:`HeaderRule`), which the reader checks when it is
      built (the rule's ``check``), refuses beside a shape, and asks whether it reads by name (its ``by_name``);
    * ``by_name``: whether the finder finds a column by its label itself (``Found``): either it or its rule does so,
      or a field's ``Label`` may name no alternatives;
    * ``spills``: whether it joins a line wider than its header back into the field ``read.spilled`` names (a
      ``Spilled`` one), as the built-in finders that cut a table below its header line do: a reader of a spilled field
      refuses any other when it is built;
    * ``check(columns, stages)``: the reader calls it when it is built, to raise ``LayoutError`` for a struct or stages
      the finder could never read (a ``Found``'s key, a ``Noted`` table of dated rows under ``stages.format``);
      *columns* are those a read's ``read.columns`` holds, the fields its cells hold that no stage states, and
      *stages* the reader's (:class:`Stages`).

    A finder over another (``Given``, ``Beside``, ``Sectioned``, ``Trailer``) shows the reader its own finder's
    ``header``, ``by_name`` and ``spills``, and hands ``check`` on: one of one's own that wraps another does so too.
    """

    @property
    def stated(self) -> frozenset[str]:
        """The fields the finder states for every row, from the file around the table (a trailer's groups)."""
        ...

    @property
    def vouches(self) -> bool:
        """Whether the file vouches for a table of no rows (a trailer that closes it): a header alone is an answer."""
        ...

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the table in *grid*, noting what it states on *read*, or raise ``ReadError``."""
        ...


class HeaderRule(typing.Protocol):
    """How a header's labels name the struct's columns: which headers a file is published under, what they drop.

    A table finder finds the header row and hands its table here, each column under its header cell (a repeated
    cell's later columns apart, by a NUL and their count); the rule returns it under the struct's labels, in the
    struct's order, a column the header lacks null, or raises ``UnknownLayoutError`` for a header it is not.

    The reader reads three more members off a rule by ``getattr``, where it has them: ``by_name``, true for a rule (or
    a finder) that finds a column by its label, so a ``Label`` may name alternatives; ``heading``, a callable that
    folds each header cell before it is looked up (``Named(heading=str.lower)``), by which a finder joining a wide line
    back into a ``Spilled`` field finds that field's column; and ``check(columns, stages)``, which it calls when it is
    built, to raise ``LayoutError`` for a struct the rule could never read (``Headers`` lacking a field every row
    holds, each :class:`Column`'s *required*): *columns* are the struct's but a ``Numbered`` and a ``Cell`` field's,
    *stages* the reader's (:class:`Stages`).
    """

    def match(self, table: Table, read: ReadContext) -> Table:
        """Return *table* under the struct's labels, in order, a column its header lacks null; or raise."""
        ...


class Shaper(typing.Protocol):
    """Reshapes a table into its row struct's columns (a wide table read long), what a reader's *shape* takes.

    A shape may also define ``check(columns, stages)``, as a format may: the reader reads it by ``getattr`` and calls it
    when it is built, to raise ``LayoutError`` for a struct or stages the shape could never read (``Long``'s keys,
    ``Keyed`` under a sheet's format); *columns* and *stages* are a format's ``check``'s (:class:`Parser`).
    """

    def shape(self, table: Table, columns: Sequence[Column], read: ReadContext) -> Table:
        """Return *table* as the struct's *columns*' labels, or raise ``ReadError``.

        *columns* are the struct's columns its cells hold, in order: a ``Numbered`` field's is none of them.
        """
        ...


class Cleaner(typing.Protocol):
    """Cleans a column's text cells before they are typed (padded with spaces, grouped in thousands).

    A cleaner may define ``check(columns, stages)``, which the reader calls when it is built, as a format's
    (:class:`Parser`).
    """

    def clean(self, cells: pl.Series, column: Column) -> pl.Series:
        """Return *column*'s *cells* cleaned, or raise ``ReadError`` naming the cell."""
        ...


def _check_extra(reads: str, extra: str, *modules: str, error: type[ValueError] = LayoutError) -> None:
    """Raise *error* where a module the extra *extra* installs (*modules*) is not, naming the extra to install.

    *reads* says what reads through them (``"Html reads HTML"``, ``"a BIFF3 workbook reads"``). Each module is found,
    not loaded, so a stage that checks its extra as it is built loads no parser.
    """
    if any(importlib.util.find_spec(module) is None for module in modules):
        msg = f"{reads} through {' and '.join(modules)}: install flatread[{extra}]"
        raise error(msg)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Stages:
    """A reader's stages, read-only: what every stage's ``check(columns, stages)`` is handed when the reader is built.

    Each kind of stage may define ``check`` (a format, a table finder, its header rule, a shape, a source, a cleaner, a
    records stage): the reader calls each it holds, and a stage over another hands it on (a ``Given``'s table, a
    ``Transcoded``'s source), so a stage refuses a struct, or stages beside it, it could never read, before any body is
    read. *table* is the reader's finder (``Header()`` where it names none); *shape* and *source* are ``None`` where it
    names none.
    """

    format: Parser
    table: TableFinder
    shape: Shaper | None = None
    source: Source | None = None


def _check(stage: object, columns: Sequence[Column], stages: Stages) -> None:
    """Call *stage*'s ``check(columns, stages)``, where it has one, as a reader does when it is built."""
    if (check := getattr(stage, "check", None)) is not None:
        check(columns, stages)


def _check_stage(stage: object, method: str, what: str, protocol: type, attributes: Sequence[str] = ()) -> None:
    """Raise ``LayoutError`` for *stage*, given as a *what*, that is none: it has no *method* of its own to call.

    A stage's class given for the stage (``Csv`` for ``Csv()``) is none, as is a class that leaves the *protocol*'s own
    stub as its *method*; a class whose *method* is a static or class method is a stage of its own. A stage lacking one
    of *attributes* (a table finder's ``stated`` and ``vouches``) is none either. One it has is not read here: a
    property that reads a setting (a trailer's ``stated``, its pattern's groups) is left to :func:`_check_settings`,
    which names a wrong one.
    """
    if not callable(getattr(stage, method, None)):
        msg = f"{stage!r} is no {what}: it has no {method}()"
        raise LayoutError(msg)
    if isinstance(stage, type) and inspect.isfunction(inspect.getattr_static(stage, method)):
        msg = f"{stage.__name__} is a {what}'s class, not a {what}: a reader takes {stage.__name__}(...)"
        raise LayoutError(msg)
    if getattr(type(stage), method, None) is getattr(protocol, method, None):
        msg = f"{stage!r} is no {what}: its {method}() is the {protocol.__name__} protocol's, which reads nothing"
        raise LayoutError(msg)
    absent = object()
    if lacked := [
        name
        for name in attributes
        if inspect.getattr_static(stage, name, absent) is absent and not hasattr(stage, name)
    ]:
        msg = f"{stage!r} is no {what}: it has no {lacked[0]}"
        raise LayoutError(msg)


def _plain(annotation: object) -> bool:
    """Return whether *annotation* is of booleans, whole numbers, text, ``None`` and ``Literal`` values alone."""
    if annotation in {bool, int, str, types.NoneType, None}:
        return True
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return True
    return origin in {typing.Union, types.UnionType} and all(map(_plain, typing.get_args(annotation)))


#: The collections a setting may be annotated as, as an error names each: a text is none of them.
_COLLECTIONS: typing.Final[Mapping[object, str]] = {
    Collection: "collection",
    Sequence: "sequence",
    tuple: "tuple",
    Mapping: "mapping",
}


def _admits(annotation: object, value: object) -> bool:
    """Return whether a setting of *annotation* may hold *value*.

    A boolean, a whole number, a text, ``None`` or a ``Literal``'s value is msgspec's to convert, strictly; a pattern is
    a compiled one of its kind (``re.Pattern[str]``'s of ``str``); a collection is no text, whose items would be read as
    its characters, a sequence's is a sequence, and each item is of its items' kind (a tuple's of its place's). Any
    other kind (a stage, a callable) is its own to check.
    """
    origin = typing.get_origin(annotation) or annotation
    args = typing.get_args(annotation)
    if origin in {typing.Union, types.UnionType}:
        return any(_admits(arm, value) for arm in args)
    if origin is re.Pattern:
        return isinstance(value, re.Pattern) and isinstance(value.pattern, args or (str, bytes))
    if origin in _COLLECTIONS:
        return _holds(origin, args, value)
    if not _plain(annotation):
        return True
    try:
        msgspec.convert(value, annotation, strict=True)
    except msgspec.ValidationError:
        return False
    return True


def _holds(origin: object, args: tuple[object, ...], value: object) -> bool:
    """Return whether *value* is a collection of the kind *origin* annotates, its items *args*' (:func:`_admits`)."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Collection):
        return False
    if origin is Mapping:
        return isinstance(value, Mapping) and (
            not args or all(_admits(args[0], key) and _admits(args[1], item) for key, item in value.items())
        )
    if origin is not Collection and not isinstance(value, Sequence):  # a set given for a sequence, which has an order
        return False
    if origin is tuple and args and args[-1] is not Ellipsis:  # a kind for each place
        return len(value) == len(args) and all(map(_admits, args, value, strict=True))
    return not args or all(_admits(args[0], item) for item in value)


def _admitted(annotation: object) -> str:
    """Return what an error says a setting of *annotation* takes: ``one of [...]``, or the kinds it takes."""
    kinds = typing.get_args(annotation) if typing.get_origin(annotation) in {typing.Union, types.UnionType} else ()
    leaves = [*kinds] or [annotation]
    if all(typing.get_origin(leaf) is typing.Literal or leaf in {types.NoneType, None} for leaf in leaves):
        values = [value for leaf in leaves for value in (typing.get_args(leaf) or (None,))]
        return f"one of {values!r}"
    named = _named(annotation)
    return f"{'an' if named[0] in 'aeiou' else 'a'} {named}"


def _named(annotation: object, *, many: bool = False) -> str:
    """Return the name an error gives a setting's kind: ``int``, ``str or None``, ``sequence of str``; *many* of them.

    A pattern is a compiled one of its kind, and a collection is named with its items' kinds (a mapping's keys' to its
    values').
    """
    origin = typing.get_origin(annotation) or annotation
    args = [arg for arg in typing.get_args(annotation) if arg is not Ellipsis]
    if origin in {typing.Union, types.UnionType}:
        return " or ".join(_named(arm, many=many) for arm in args)
    if origin is re.Pattern:
        return f"compiled pattern{'s' * many} of {' or '.join(map(_named, args)) or 'str or bytes'}"
    if origin in _COLLECTIONS:
        items = (" to " if origin is Mapping else " and ").join(_named(arg, many=True) for arg in args)
        return f"{_COLLECTIONS[origin]}{'s' * many}{f' of {items}' if items else ''}"
    if annotation in {types.NoneType, None}:
        return "None"
    name = getattr(annotation, "__name__", None)
    return name if isinstance(name, str) else repr(annotation)


def _check_setting(setting: str, value: object, annotation: object) -> None:
    """Raise ``LayoutError`` for *setting* (``the Csv's closing``) holding a *value* its *annotation* does not admit."""
    if not _admits(annotation, value):
        msg = f"{setting} is {value!r}, not {_admitted(annotation)}"
        raise LayoutError(msg)


def _check_settings(stage: object, owner: str = "the") -> None:
    """Refuse a stage or a marker whose setting its annotation does not admit (``"never"``, ``"yes"``), and its stages'.

    Each setting of a dataclass (a stage, a marker such as ``Label`` or ``Numbered``) is held to its annotation, as
    :func:`_admits` reads one: a text where a collection is due is refused,
    as are a pattern that is no compiled one of ``str`` and a sequence holding one. A stage a setting holds (a finder's
    header rule, a ``Given``'s table) is checked as a stage is. *owner* opens the error: a marker's names its field
    (``the field 'row''s``).
    """
    if isinstance(stage, type):
        return
    if not dataclasses.is_dataclass(stage):
        return
    settings = {field.name: field.type for field in dataclasses.fields(stage) if field.init}
    named = type(stage).__name__
    whose = f"{named}'" if named.endswith("s") else f"{named}'s"  # Headers' unread, as Csv's closing
    for name, annotation in settings.items():
        value = getattr(stage, name)
        _check_setting(f"{owner} {whose} {name}", value, annotation)
        _check_settings(value)


class _FrozenMapping[K, V](Mapping[K, V]):
    """A copy of a mapping no caller can change: shown as a dict and equal to one, hashed by its items where they hash.

    A library that takes a dict alone (lxml's namespaces) is handed ``dict(mapping)``.
    """

    __slots__ = ("_items",)

    def __init__(self, items: Mapping[K, V]) -> None:
        self._items = dict(items)

    @typing.override
    def __getitem__(self, key: K) -> V:
        return self._items[key]

    @typing.override
    def __iter__(self) -> Iterator[K]:
        return iter(self._items)

    @typing.override
    def __len__(self) -> int:
        return len(self._items)

    @typing.override
    def __repr__(self) -> str:
        return repr(self._items)

    @typing.override
    def __hash__(self) -> int:
        return hash(frozenset(self._items.items()))


#: A mapping of no items, read-only, shown as ``{}``: the plain default of a stage's mapping setting.
_NO_ITEMS: typing.Final[Mapping[typing.Any, typing.Any]] = _FrozenMapping({})


def _freeze(stage: DataclassInstance) -> None:
    """Hold each collection setting of a frozen dataclass *stage* as a copy of its own, which no caller can change.

    A sequence's copy is a tuple, a set's (a collection given as a set) a frozenset, and a mapping's a read-only one
    (:class:`_FrozenMapping`, shown as a dict), each item frozen by its own kind (``Headers``' lacking: a sequence of
    collections), so a stage keeps what it was built with, and is hashable where its kinds are. A text, or any value
    that is no collection of its setting's kind, is kept as given, for :func:`_check_settings` to refuse.
    """
    for field in dataclasses.fields(stage):
        value = getattr(stage, field.name)
        if (frozen := _frozen(field.type, value)) is not value:
            object.__setattr__(stage, field.name, frozen)


def _frozen(annotation: object, value: object) -> object:
    """Return *value*, a setting of *annotation*, frozen as :func:`_freeze` holds it, or *value* itself where it is."""
    origin = typing.get_origin(annotation) or annotation
    args = typing.get_args(annotation)
    if origin in {typing.Union, types.UnionType}:
        for arm in args:
            if (frozen := _frozen(arm, value)) is not value:
                return frozen
        return value
    if origin not in _COLLECTIONS or isinstance(value, (str, bytes)) or not isinstance(value, Collection):
        return value
    if origin is Mapping:
        return _FrozenMapping(value) if isinstance(value, Mapping) else value
    if origin is not Collection and not isinstance(value, Sequence):  # a set for a sequence, which has an order
        return value
    item = args[0] if args and (origin is not tuple or args[-1] is Ellipsis) else None
    items = [each if item is None else _frozen(item, each) for each in value]
    return frozenset(items) if origin is Collection and isinstance(value, AbstractSet) else tuple(items)


# Each is shown, by help() and a repr, and pickled as the public module's that exports it.
_exported("flatread.extend", Cells, Cleaner, HeaderRule, Lines, Parser, PdfLine, ReadContext, Records, Shaper, Source)
_exported("flatread.extend", Stages, Stream, Table, TableFinder)  # and Element, Grid and Kind, aliases, keep their own
