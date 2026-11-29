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
import inspect
import re
import types
import typing
from collections.abc import Collection, Mapping, Sequence

import msgspec
import polars as pl

from flatread._columns import Column
from flatread.errors import LayoutError

if typing.TYPE_CHECKING:
    from flatread._stages import Layout as _Layout

#: A PDF's layout (:class:`flatread.Layout`): an alias, as the module that defines it builds on this one.
type Layout = _Layout

__all__ = [
    "Cells",
    "Cleaner",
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
    *numbers* each row's number in the file, which an error names it by. A blank line is a row of one empty cell.
    *separator* is the character its format split each line's cells at (a CSV's; ``None`` for a grid laid out
    otherwise, a fixed-width file's), which joins a wide line's surplus cells back into a ``Spilled`` field: a finder
    of one's own that builds a grid of its lines keeps its format's (``dataclasses.replace(grid, ...)``).
    """

    cells: pl.DataFrame
    widths: pl.Series
    raw: pl.Series
    numbers: pl.Series
    separator: str | None = None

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
    *kinds* the same shape, each cell's :data:`Kind` (null where empty), or ``None`` where every cell is text (a
    document's records); *floats* a number cell's value and *moments* a moment cell's, null elsewhere. *raw* is each
    row's text, its cells joined by tabs up to its last filled one (what a title matches), *numbers* each row's number
    in the file. A format that knows its table's labels (a document's records, an SDMX message's attributes) names
    them as *header*: then every row is a row. *blank_rows* is what an empty row inside a table is, which a finder
    that reads a table's rows to its end holds it to: ``"refuse"``, raised; ``"drop"``, no row; ``"keep"``, a row of
    no values (``Sheet(blank_rows=...)``).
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
    stop = height if end is None else end if end >= 0 else height + end
    return start, max(stop - start, 0)


@dataclasses.dataclass(frozen=True)
class Table:
    """A file's table: its cells' text under its header's labels, each row's number, and its cells' kinds if known.

    *kinds*, *floats* and *moments* are a :class:`Cells` grid's, their columns named as *cells*' are: ``None`` for a
    table of text alone. *written* are the labels of columns a stage wrote as text in a table of kinds (a long table's
    keys, from its header), typed by the rules for text, whatever their kinds.
    """

    cells: pl.DataFrame
    numbers: pl.Series
    kinds: pl.DataFrame | None = None
    floats: pl.DataFrame | None = None
    moments: pl.DataFrame | None = None
    written: frozenset[str] = frozenset()

    def frames(self) -> list[pl.DataFrame | None]:
        """Return the table's frames, all of one shape: its text, kinds, floats and moments."""
        return [self.cells, self.kinds, self.floats, self.moments]

    def with_frames(self, frames: Sequence[pl.DataFrame | None], numbers: pl.Series) -> Table:
        """Return a table of *frames*, as :meth:`frames` orders them, and *numbers*."""
        cells, kinds, floats, moments = frames
        assert cells is not None  # noqa: S101 (a table always has its text)
        return Table(cells, numbers, kinds, floats, moments, self.written & set(cells.columns))


@dataclasses.dataclass
class ReadContext:
    """What one read of one body has learned so far, for the stages after the one that learned it.

    A reader makes one per read, so a stage never keeps a read's state on itself and one reader serves every thread.
    *stated* holds the text of the fields a stage reads once for every row (a trailer's stamp), by field; *cells* the
    stated fields one sheet cell states (a ``Cell``'s), each a table of that cell alone, its kind kept, typed as a cell
    of its column would be. *matches* holds the regex matches a stage found (``matches["trailer"]``); *member* the name
    of the zip member opened, if one was.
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
    """Opens a body as the stream of the file its format reads: a zip's member, read as it inflates."""

    def open(self, body: bytes, read: ReadContext) -> contextlib.AbstractContextManager[Stream]:
        """Return the file in *body*, open as a stream, noting on *read* what it opened; or raise ``ReadError``."""
        ...


class Parser(typing.Protocol):
    """Reads a file into its grid: a format (``Csv``, ``Sheet``), what a reader's *format* takes."""

    def grid(self, stream: Stream, read: ReadContext) -> Grid:
        """Return the file's rows, read from *stream*, or raise ``ReadError``."""
        ...


class Records(typing.Protocol):
    """Reads a document's records out of its lines of text (a PDF's), each record its cells by field."""

    def records(
        self, lines: Sequence[PdfLine], layout: Layout | None, read: ReadContext
    ) -> Sequence[Mapping[str, str | None]]:
        """Return each record's text cells by field name (a field it lacks is no value), or raise ``ReadError``."""
        ...


class TableFinder(typing.Protocol):
    """Finds a file's table in its grid: where its header is, where its rows start and end, what it states.

    A finder that joins a line wider than its header back into the field ``read.spilled`` names (a ``Spilled`` one),
    as the built-in finders that cut a table below its header line do, sets ``spills`` true: a reader of a spilled
    field refuses any other when it is built.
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
    struct's order, a column the header lacks null, or raises ``UnknownLayoutError`` for a header it is not. A rule
    (or a finder) that finds a column by its label sets ``by_name`` true, so a ``Label`` may name alternatives.
    """

    def check(self, columns: Sequence[Column], required: Collection[str]) -> None:
        """Raise ``LayoutError`` if the rule could never read the struct of *columns*, *required* its fields'."""
        ...

    def match(self, table: Table, read: ReadContext) -> Table:
        """Return *table* under the struct's labels, in order, a column its header lacks null; or raise."""
        ...


class Shaper(typing.Protocol):
    """Reshapes a table into its row struct's columns (a wide table read long), what a reader's *shape* takes."""

    def shape(self, table: Table, columns: Sequence[Column], read: ReadContext) -> Table:
        """Return *table* as the struct's *columns*' labels, or raise ``ReadError``.

        A shape that reads the struct's columns by name may also define ``check(columns, table)``, as a format may,
        which the reader calls when it is built to raise ``LayoutError`` for a struct it could never read.

        *columns* are the struct's columns its cells hold, in order: a ``Numbered`` field's is none of them.
        """
        ...


class Cleaner(typing.Protocol):
    """Cleans a column's text cells before they are typed (padded with spaces, grouped in thousands)."""

    def clean(self, cells: pl.Series, column: Column) -> pl.Series:
        """Return *column*'s *cells* cleaned, or raise ``ReadError`` naming the cell."""
        ...


def _check_stage(stage: object, method: str, what: str, protocol: type, attributes: Sequence[str] = ()) -> None:
    """Raise ``LayoutError`` for *stage*, given as a *what*, that is none: it has no *method* of its own to call.

    A stage's class given for the stage (``Csv`` for ``Csv()``) is none, as is a class that leaves the *protocol*'s own
    stub as its *method*; a class whose *method* is a static or class method is a stage of its own. A stage lacking one
    of *attributes* (a table finder's ``stated`` and ``vouches``) is none either.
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
    if lacked := [name for name in attributes if not hasattr(stage, name)]:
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


def _admitted(annotation: object) -> str:
    """Return what an error says a setting of *annotation* takes: ``one of [...]``, or the kinds it takes."""
    kinds = typing.get_args(annotation) if typing.get_origin(annotation) in {typing.Union, types.UnionType} else ()
    leaves = [*kinds] or [annotation]
    if all(typing.get_origin(leaf) is typing.Literal or leaf in {types.NoneType, None} for leaf in leaves):
        values = [value for leaf in leaves for value in (typing.get_args(leaf) or (None,))]
        return f"one of {values!r}"
    kinds = " or ".join("None" if name == "NoneType" else name for leaf in leaves for name in [_named(leaf)])
    return f"{'an' if kinds[0] in 'aeiou' else 'a'} {kinds}"


def _named(annotation: object) -> str:
    """Return the name an error gives a setting's kind: ``int``, ``bool``."""
    name = getattr(annotation, "__name__", None)
    return name if isinstance(name, str) else repr(annotation)


def _check_settings(stage: object, owner: str = "the") -> None:
    """Refuse a stage or a marker whose setting its annotation does not admit (``"never"``, ``"yes"``), and its stages'.

    A setting annotated as booleans, whole numbers, text, ``None`` or ``Literal`` values is checked by msgspec's strict
    conversion; one of any other kind (a pattern, a collection) is its own stage's
    to check. A stage a setting holds (a finder's header rule, a ``Given``'s table) is checked as a stage is. *owner*
    opens the error: a marker's names its field (``the field 'row''s``).
    """
    if not dataclasses.is_dataclass(stage) or isinstance(stage, type):
        return
    for field in dataclasses.fields(stage):
        if not field.init:
            continue
        value = getattr(stage, field.name)
        if not _plain(field.type):
            _check_settings(value)
            continue
        try:
            msgspec.convert(value, field.type, strict=True)
        except msgspec.ValidationError:
            msg = f"{owner} {type(stage).__name__}'s {field.name} is {value!r}, not {_admitted(field.type)}"
            raise LayoutError(msg) from None
