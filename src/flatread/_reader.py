"""A reader: a row struct and the stages that read a body into it, typed by the one engine for every format."""

import contextlib
import io
import re
import typing
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet

import msgspec
import polars as pl

from flatread._columns import Column, _exported, _panicked
from flatread._engine import Engine
from flatread._model import (
    Cleaner,
    Parser,
    ReadContext,
    Shaper,
    Source,
    Stages,
    Stream,
    TableFinder,
    _check,
    _check_setting,
    _check_settings,
    _check_stage,
)
from flatread.errors import EmptyBodyError, LayoutError, ReadError

if typing.TYPE_CHECKING:
    from flatread._model import Cells
    from flatread._stages import Sheet

__all__ = ["Reader", "frame_and_context"]


class Reader[RowT: msgspec.Struct]:
    """Reads a body into rows of *row*: opened by *source*, read by *format*, its table found, shaped, cleaned, typed.

    *row* is the schema: each field's column is its ``Label``, or its own name where it has none, and its markers
    (``Label``, ``Format``, ...: :mod:`flatread` exports them) say how its cells are written. *source* opens the
    body as a stream (``Zip(member=...)``; by default the body as it is); *format* reads it into a grid
    (``Csv(separator="|")``, ``Sheet(sheet="DATA")``); *table* finds the table in it (the first row its header, unless
    another finder is given: ``Trailer(...)``, ``Titled(...)``); *shape* reshapes it (``Long(keys=...)``); *cells*
    cleans each column's text (``Padded()``, or a sequence of cleaners, in order). The engine then types every cell by
    its field, strictly: *null_values* are the file's words for no value, and a ``Numbered`` field, which no cell
    holds, is each row's number. *empty* is whether a table of no rows is an answer; ``None`` leaves it to the table
    stage (a trailer vouches for one, a header does not). It judges the table the finder found, before a shape
    reshapes it: a header and no rows is a table of none, and a table of rows whose every value ``Long(...,
    empty_cells="drop")`` drops is an answer of no rows. A source or a format read part by part (``Zip(member=...,
    every=True)``, ``Sheet(sheet=re.compile(...), every=True)``) has each part read so, as a file of its own, and the
    typed parts concatenated: *empty* is then the whole table's rule, the parts' rows summed. A reader reads in parts
    by one of the two, not both. A stage that is none of its kind (a format with no ``grid()``, a cleaner with no
    ``clean()``) raises ``LayoutError`` when the reader is built.

    A read has two outputs: :meth:`frame`, a DataFrame of the struct's fields, and :meth:`rows`, a list of the struct.
    A reader is immutable and holds no read's state: one serves every body and every thread.
    """

    __slots__ = (
        "_cells",
        "_empty",
        "_engine",
        "_format",
        "_given",
        "_null_values",
        "_parted",
        "_shape",
        "_source",
        "_stated",
        "_table",
        "_typed",
    )

    def __init__(  # noqa: PLR0913 (a reader's stages)
        self,
        row: type[RowT],
        format: Parser,  # noqa: A002 (the stage's name)
        *,
        table: TableFinder | None = None,
        shape: Shaper | None = None,
        cells: Cleaner | Iterable[Cleaner] | None = (),
        source: Source | None = None,
        null_values: Collection[str] = (),
        empty: bool | None = None,
    ) -> None:
        from flatread._stages import Header, Sheet  # noqa: PLC0415 (the default finder, built on this module)

        if format is None:
            msg = "a reader reads its body by a format (Csv(), Sheet(), ...), not None"
            raise LayoutError(msg)
        _stage(format, "grid", "format", Parser)
        _stage(table, "find", "table finder", TableFinder, ("stated", "vouches"))
        _stage(shape, "shape", "shape", Shaper)
        _stage(source, "open", "source", Source)
        cleaners = _cleaners(cells)
        for stage in (format, table, shape, source, *cleaners):
            _check_settings(stage)
        _check_setting("the Reader's null_values", null_values, Collection[str])
        _check_setting("the Reader's empty", empty, bool | None)
        given: dict[str, object] = {"table": table, "shape": shape, "source": source}
        given |= {"cells": cells if len(cleaners) == 1 and cleaners[0] is cells else list(cleaners)}
        given |= {"null_values": list(null_values), "empty": empty}
        self._given = {name: value for name, value in given.items() if value is not None and value != []}
        self._format = format
        self._table: TableFinder = Header() if table is None else table
        self._shape = shape
        self._cells = cleaners
        self._source = source
        self._empty = self._table.vouches if empty is None else empty
        self._null_values = tuple(null_values)
        self._engine = Engine(
            row,
            null_values=null_values,
            exact=getattr(format, "exact", False),
            moments=getattr(format, "moments", False),
        )
        self._parted, by_name = _parted(source, format, self._engine, self._table)
        #: The fields a stage states for every row, known when the reader is built (a finder's, a part's name's): no
        #: column of the file holds one, so a format that lays its cells out by the struct (an XML record's, an SDMX
        #: message's) lays out none for one.
        self._stated = frozenset(self._table.stated) | by_name
        celled = _check_layout(format, self._table, shape, self._engine, by_name, source=source, cleaners=cleaners)
        _check_given(self._table, self._engine, cleaners)
        _check_spilled(format, self._table, self._engine, self._table.stated | by_name)
        # A sheet that is a header and its rows, read with nothing between, has a typed read of its own (Sheet.typed):
        # each column of its grid that holds its field's kind alone is its values, and the finder and the engine read
        # the grid only where a column holds another. A column's kind then says what each of its cells is, but for a
        # flag's (its words are text) and a Joined field's: their text columns are the grid's to read, as is a Cell's,
        # which no column holds, and a carried field's, whose empty cells are the ones above. A CSV's grid is typed as
        # fast (Csv.grid). A part's name states its own fields, which its sheet's header lacks, and a numbered field is
        # no column of it.
        direct = (
            isinstance(format, Sheet)
            and all(column.flag is None for column in self._engine.held)
            and not self._engine.carried
            and isinstance(self._table, Header)
            and self._table.header is None
            and self._table.header_row == 1  # the one load reads the sheet's first row as its header
            and shape is None
            and not cleaners
            and not self._engine.as_written
            and not self._engine.texts
            and not celled
        )
        self._typed = (
            {
                column.label: self._engine.dtypes[column.field]
                for column in self._engine.held
                if column.field not in by_name
            }
            if direct
            else None
        )

    @typing.override
    def __repr__(self) -> str:
        given = [f"{name}={value!r}" for name, value in self._given.items()]
        return f"Reader({', '.join([self._engine.row.__name__, repr(self._format), *given])})"

    def frame(self, body: bytes) -> pl.DataFrame:
        """Read *body* into a DataFrame of the row's fields, typed, or raise ``ReadError``."""
        return self._read(body)[0]

    def rows(self, body: bytes) -> list[RowT]:
        """Read *body* into typed rows, one struct a row, or raise ``ReadError``."""
        return self._engine.rows(self.frame(body))

    def _read(self, body: bytes) -> tuple[pl.DataFrame, ReadContext]:
        """Read *body* as :meth:`frame` does, and return what the read learned with it (a trailer's match)."""
        if self._parted is not None:
            return self._parts(body)
        read = self._context(body)
        return self._part(self._opened(body, read), read, self._format, empty=self._empty)[0], read

    def _parts(self, body: bytes) -> tuple[pl.DataFrame, ReadContext]:
        """Read each of the body's parts as a file of its own, its name stating fields, and concatenate them.

        A part of no rows is an answer: the reader's *empty* judges the parts' found tables as one. A body of no parts
        raises ``EmptyBodyError``, unless the reader takes a table of none, which reads it as no rows.
        """
        parts, found, read = [], 0, self._context(body)
        # A panic opening the parts (a workbook its every sheet's read from, a zip's next member) is no part's.
        with _unpanicked(None), contextlib.closing(self._each(body, read)) as each:
            for match, opened, format in each:  # noqa: A001 (the part's format)
                read = self._context(body)
                read.member = match.string
                read.stated.update(match.groupdict())
                read.stated_at.update(dict.fromkeys(match.groupdict(), "the part's name"))
                frame, rows = self._part(opened, read, format, empty=True)
                parts.append(frame)
                found += rows
        if not parts and not self._empty:
            msg = f"the {'source' if self._parted is self._source else 'format'} found no part in the body"
            raise EmptyBodyError(msg)
        _check_empty(found, empty=self._empty)
        return pl.concat(parts) if parts else pl.DataFrame(schema=self._engine.dtypes), read

    def _each(
        self, body: bytes, read: ReadContext
    ) -> Generator[tuple[re.Match[str], contextlib.AbstractContextManager[Stream], Parser]]:
        """Yield each part's match, its stream's opener and its format: a source's members, or the file's own parts."""
        if self._parted is self._source:
            members = typing.cast("_Parts[contextlib.AbstractContextManager[Stream]]", self._source.each(body))  # ty: ignore[unresolved-attribute]
            with _closing(members) as each:
                for match, opened in each:
                    yield match, opened, self._format
            return
        with self._opened(body, read) as stream:  # the one file, its parts read from it in turn (a workbook's sheets)
            data = stream.read()
        formats = typing.cast("_Parts[Parser]", self._format.each(data))  # ty: ignore[unresolved-attribute] (every's)
        with _closing(formats) as each:
            for match, format in each:  # noqa: A001 (the part's format)
                yield match, contextlib.nullcontext(io.BytesIO(data)), format

    def _context(self, body: bytes) -> ReadContext:
        return ReadContext(
            body,
            columns={column.field: column for column in self._engine.held if column.field not in self._stated},
            row=self._engine.row,
            required=self._engine.required - self._engine.numbered.keys() - self._stated,
            null_values=frozenset(self._null_values),
            empty=self._empty,
            spilled=self._engine.spilled,
        )

    def _part(
        self,
        opened: contextlib.AbstractContextManager[Stream],
        read: ReadContext,
        format: Parser,  # noqa: A002 (the part's format)
        *,
        empty: bool,
    ) -> tuple[pl.DataFrame, int]:
        """Read the file *opened* opens by *format* into the typed frame and its found table's count of rows.

        A found table of no rows is refused unless *empty*.
        """
        try:
            with _unpanicked(read.member):
                frame, found = self._typed_frame(opened, read, format)
                _check_empty(found, empty=empty)
        except ReadError as e:
            e.member = e.member or read.member  # where in the zip, or in the workbook, it went wrong
            raise
        return frame, found

    def _typed_frame(
        self,
        opened: contextlib.AbstractContextManager[Stream],
        read: ReadContext,
        format: Parser,  # noqa: A002 (the part's format)
    ) -> tuple[pl.DataFrame, int]:
        """Return the typed frame, and the count of rows of the table the finder found, before any shape."""
        with opened as stream:
            grid = format.grid(stream, read)
        if self._typed is not None:  # a sheet's header and its rows, each column of its field's kind: its values
            sheet, cells = typing.cast("Sheet", format), typing.cast("Cells", grid)  # set for a Sheet alone
            if (table := sheet.typed(cells, self._typed, self._null_values)) is not None:
                with contextlib.suppress(ReadError):  # the grid's reading raises it, naming the cell by its line
                    return self._engine.frame(table, read), table.cells.height  # a header and its rows, unshaped
        found = self._table.find(grid, read)
        table = found if self._shape is None else self._shape.shape(found, self._engine.held, read)
        return self._engine.frame(table, read, self._cells, found.numbers), found.cells.height

    @contextlib.contextmanager
    def _opened(self, body: bytes, read: ReadContext) -> Generator[Stream]:
        if self._source is None:
            yield io.BytesIO(body)
        else:
            with self._source.open(body, read) as stream:
                yield stream


@contextlib.contextmanager
def _unpanicked(member: str | None) -> Generator[None]:
    """Raise a Rust panic inside (pyo3's ``PanicException``, a ``BaseException``) as ``ReadError``, naming *member*."""
    try:
        yield
    except BaseException as e:
        if not _panicked(e):
            raise
        msg = f"the body made the reader's Rust code panic, as no file of the format does: {e}"
        raise ReadError(msg, member=member) from e


def frame_and_context(reader: Reader[typing.Any], body: bytes) -> tuple[pl.DataFrame, ReadContext]:
    """Read *body* as ``reader.frame`` does, and return the read's context with the frame: what the read learned.

    For a stage of one's own built on another reader, as :class:`~flatread.Derived` is: the context holds what
    each stage noted (a trailer's match, the zip member read, the fields a finder stated). A read in parts (``every``)
    reads each part with a context of its own, and returns the last part's. A reader's own outputs are
    :meth:`Reader.frame` and :meth:`Reader.rows`.
    """
    return reader._read(body)  # noqa: SLF001 (the reader's read, its context kept)


def _parted(
    source: Source | None,
    format: Parser,  # noqa: A002 (the stage's name)
    engine: Engine[typing.Any],
    table: TableFinder,
) -> tuple[object | None, frozenset[str]]:
    """Return the stage a reader reads a table in parts by, if any, and the fields its parts' names state.

    A source or format read part by part (a zip of a file a day, a workbook of a sheet a year) states the fields its
    parts' names do, as no finder does. Both read in parts, a group naming no field, and one the finder states too
    raise ``LayoutError``.
    """
    parted = [(what, stage) for what, stage in (("source", source), ("format", format)) if getattr(stage, "every", 0)]
    if len(parted) > 1:
        msg = "a reader reads a table in parts by its source or by its format, not both"
        raise LayoutError(msg)
    if not parted:
        return None, frozenset()
    what, stage = parted[0]
    by_name = frozenset(getattr(stage, "stated", ()))
    if numbered := sorted(by_name & engine.numbered.keys()):
        msg = f"the {what}'s groups {numbered} name Numbered fields, which no stage states: each is a row's number"
        raise LayoutError(msg)
    if stray := by_name - {column.field for column in engine.held}:
        msg = f"the {what}'s groups {sorted(stray)} name no field of {engine.row.__name__}"
        raise LayoutError(msg)
    if spanned := sorted(by_name & {column.field for column in engine.held if column.span is not None}):
        msg = f"the {what}'s groups {spanned} name fields of a Span, which a stated field takes none"
        raise LayoutError(msg)
    if twice := by_name & table.stated:
        msg = f"the fields {sorted(twice)} are stated by the {what}'s groups and the table finder both"
        raise LayoutError(msg)
    return stage, by_name


def _stage(stage: object, method: str, what: str, protocol: type, attributes: Sequence[str] = ()) -> None:
    """Raise ``LayoutError`` for a *stage* given as a reader's *what* that is none of its kind; ``None`` is none."""
    if stage is None:
        return
    if isinstance(stage, Collection) and not callable(getattr(stage, method, None)) and what == "shape":
        msg = f"{stage!r} is no shape: it has no shape(), and a reader takes one shape"
        raise LayoutError(msg)
    _check_stage(stage, method, what, protocol, attributes)


def _cleaners(cells: object) -> tuple[Cleaner, ...]:
    """Return the cleaners *cells* names, in order: none, one, or a sequence of them; or raise ``LayoutError``.

    A set or a mapping has no order to clean in, and a text is no cleaner, so either is refused, as is any item that
    has no ``clean()``.
    """
    if cells is None:
        return ()
    if callable(getattr(cells, "clean", None)):
        _check_stage(cells, "clean", "cleaner", Cleaner)
        return (typing.cast("Cleaner", cells),)
    if isinstance(cells, (str, bytes, AbstractSet, Mapping)) or not isinstance(cells, Iterable):
        msg = f"{cells!r} is no cleaner, nor cleaners in order: cells takes a cleaner or a sequence of them"
        raise LayoutError(msg)
    cleaners = tuple(cells)
    for cleaner in cleaners:
        _check_stage(cleaner, "clean", "cleaner", Cleaner)
    return typing.cast("tuple[Cleaner, ...]", cleaners)


def _check_layout(  # noqa: PLR0912, PLR0913 (a branch for each refusal, of the reader's stages)
    format: Parser,  # noqa: A002 (the stage's name)
    table: TableFinder,
    shape: Shaper | None,
    engine: Engine[typing.Any],
    parts: Collection[str],
    *,
    source: Source | None,
    cleaners: Sequence[Cleaner],
) -> list[str]:
    """Raise ``LayoutError`` for a struct the stages cannot read as declared; return its ``Cell`` fields.

    A format that decodes its own bytes (``decodes``: an XML or HTML document, a sheet, a PDF) takes no ``Transcoded``
    source; a ``Cell`` or ``NumberText`` field needs a sheet, and a ``NonFinite`` one's words a format that writes
    text; a ``Link`` needs a format that reads a cell's link (``links``: ``Html``, ``HtmlRecords``); an ``Annotation``
    needs an SDMX message's series (``Sdmx(rows="series")``); a ``Span`` needs ``Fixed``; each stage's own
    ``check(columns, stages)`` refuses a struct or stages beside it it could never read (``Fixed``'s spans,
    ``XmlRecords``' paths, ``Sdmx``'s series key, ``Long``'s keys, ``Found``'s key, a ``Noted`` table of dated rows
    under a format that is no sheet's, ``Keyed`` under a sheet's); a header rule takes no shape; a carried field takes
    no long table out of the wide table's order; a ``Label``'s alternatives need a header read by name.
    """
    from flatread._stages import Fixed, Long, Sdmx, Sheet, Transcoded, _sources  # noqa: PLC0415

    if getattr(format, "decodes", False) and any(isinstance(stage, Transcoded) for stage in _sources(source)):
        reads = (
            "reads a message's own bytes, as UTF-8, and refuses one declared in another encoding: it takes no"
            " Transcoded source"
            if isinstance(format, Sdmx)
            else "decodes its own bytes, in the encoding its file declares: it takes no Transcoded source, which hands"
            " it UTF-8"
        )
        msg = f"{type(format).__name__} {reads}"
        raise LayoutError(msg)
    held = engine.held
    if numbered := sorted(engine.numbered.keys() & table.stated):  # a trailer's or a title's group, a given value
        msg = f"the table finder states the fields {numbered}, which are Numbered: each is a row's number"
        raise LayoutError(msg)
    if stray := sorted(table.stated - {column.field for column in held}):
        msg = f"the table finder states {stray}, which are no fields of {engine.row.__name__}"
        raise LayoutError(msg)
    # A Cell field takes no column: one sheet cell states it (Sheet.grid notes it), so no header names it.
    celled = [column.field for column in held if column.cell is not None]
    # A NumberText field's text cells are told from its number cells by their kind, which only a sheet stores.
    if (celled or engine.number_text) and not isinstance(format, Sheet):
        msg = (
            f"the field {celled[0]!r} is a Cell's, which only a sheet's reader reads"
            if celled
            else f"the fields {sorted(engine.number_text)} are NumberText, whose cells only a sheet stores"
        )
        raise LayoutError(msg)
    # A Link field's cell is its link's href, which only a page's format reads (Html, HtmlRecords).
    if engine.links and not getattr(format, "links", False):
        msg = (
            f"the fields {sorted(engine.links)} read a cell's Link, which only an HTML reader (Html, HtmlRecords) reads"
        )
        raise LayoutError(msg)
    # A sheet stores a NaN or an infinity as a number cell's value, and reads no text as one: it writes no word for it.
    if engine.non_finite_words and isinstance(format, Sheet):
        msg = f"the fields {sorted(engine.non_finite_words)} name NonFinite's words, and a sheet stores its numbers"
        raise LayoutError(msg)
    annotated = [column.field for column in held if column.annotation is not None]
    if annotated and not (isinstance(format, Sdmx) and format.rows == "series"):
        msg = f"the fields {annotated} read an SDMX series' Annotation, which only Sdmx(rows='series') reads"
        raise LayoutError(msg)
    # A field a part's name states is no column of the part: its cells hold none.
    cells_hold = [column for column in held if column.field not in parts]
    _check_held(cells_hold, table, engine)
    stages = Stages(format=format, table=table, shape=shape, source=source)
    for stage in (source, format, shape, *cleaners):  # each stage's own check, of the columns its cells hold
        _check(stage, cells_hold, stages)
    if not isinstance(format, Fixed) and (spanned := [column.field for column in held if column.span is not None]):
        msg = f"the fields {spanned} name a Span, a fixed-width column's place, which only Fixed reads"
        raise LayoutError(msg)
    header = getattr(table, "header", None)  # a finder's header rule, which a finder of its own may lack
    if header is not None:
        _check(header, [column for column in held if column.field not in celled], stages)
        if shape is not None:
            msg = "a header rule reads the struct's columns and a shape the table as written: a reader takes one"
            raise LayoutError(msg)
    # A carried field is filled once the table is shaped, row by row: a long one's rows in the wide table's order.
    if engine.carried and isinstance(shape, Long) and (shape.by_key or shape.empty_cells == "drop"):
        msg = (
            f"the fields {sorted(engine.carried)} are carried down the long table's rows, which a long table that"
            " drops its empty cells or runs key by key holds out of the wide table's order"
        )
        raise LayoutError(msg)
    # A finder or rule that finds a column by its label declares it (by_name), so a Label may name alternatives.
    aliased = [column.field for column in held if column.aliases]
    if aliased and not (getattr(header, "by_name", False) or getattr(table, "by_name", False)):
        msg = f"the fields {aliased} name Label alternatives, which only a header read by name takes"
        raise LayoutError(msg)
    # A finder's own, of the columns a read's context holds: those its cells hold that no stage states.
    _check(table, [column for column in cells_hold if column.field not in table.stated], stages)
    return celled


def _check_given(table: TableFinder, engine: Engine[typing.Any], cleaners: Sequence[Cleaner]) -> None:
    """Raise ``LayoutError`` for a ``Given`` value its field refuses, which every read would refuse.

    Each is typed and checked as a read types it (:meth:`Engine.stated`), cleaned and its words for no value read, so
    the error names the value and what refuses it (``the 'code' value '3.7' of the given values is not a whole
    number``).
    """
    from flatread._stages import Given, _finders  # noqa: PLC0415 (built on this module)

    for given in (finder for finder in _finders(table) if isinstance(finder, Given)):
        for column in (column for column in engine.columns if column.field in given.values):
            try:
                engine.stated(column, given.values[column.field], cleaners, "the given values")
            except ReadError as e:
                raise LayoutError(str(e)) from e


def _check_held(cells_hold: Sequence[Column], table: TableFinder, engine: Engine[typing.Any]) -> None:
    """Raise ``LayoutError`` for a struct of no field a table's cells hold, whose every read would refuse its rows.

    *cells_hold* are the fields no part's name states; of them, a ``Cell``'s and those the table finder states (a
    given value, a trailer's group) hold no column either, and a ``Numbered`` field none of them is.
    """
    if not [column for column in cells_hold if column.field not in table.stated and column.cell is None]:
        msg = (
            f"no field of {engine.row.__name__} is read from a cell of its table: each is Numbered, a Cell's or one a"
            f" stage states ({engine.fields}), so no row of a file could be read"
        )
        raise LayoutError(msg)


def _check_spilled(format: Parser, table: TableFinder, engine: Engine[typing.Any], stated: Collection[str]) -> None:  # noqa: A002
    """Raise ``LayoutError`` where the stages could never join a wide line back into the struct's ``Spilled`` field.

    The field is none of *stated*, the fields a stage states, which no line holds. A wide line's surplus cells are
    joined back by the separator, so the format is a ``Csv`` that quotes nothing, and by the header's place of the
    field's label, so the finder cuts the table below a header line and says it joins them (``spills``: ``Header``,
    ``Preamble``, ``Titled``, ``Noted``, a ``Given``, ``Sectioned`` or ``Trailer`` over one), where any other refuses
    the line, or reads no header.
    """
    from flatread._stages import Csv  # noqa: PLC0415 (built on this module)

    if (spilled := engine.spilled) is None:
        return
    if not isinstance(format, Csv) or format.quote is not None:
        msg = (
            f"the field {spilled!r} is Spilled, which only a Csv that quotes nothing (quote=None) reads, not {format!r}"
        )
        raise LayoutError(msg)
    if spilled in stated:
        msg = f"the field {spilled!r} is Spilled, and a stage states it, so no row spills into it"
        raise LayoutError(msg)
    if not getattr(table, "spills", False):
        msg = (
            f"the field {spilled!r} is Spilled, which only a table below its header line reads (Header, Preamble,"
            f" Titled, Noted, or a Given, Sectioned or Trailer over one), not {table!r}"
        )
        raise LayoutError(msg)


#: What a stage read part by part returns: each part's match (its name the matched string) and what reads it.
type _Parts[T] = Iterable[tuple[re.Match[str], T]]


@contextlib.contextmanager
def _closing[T](parts: _Parts[T]) -> Generator[_Parts[T]]:
    """Yield *parts*, a stage's ``each``, and close it after if it has ``close`` (a generator's), as it ended or not."""
    try:
        yield parts
    finally:
        if (close := getattr(parts, "close", None)) is not None:
            close()


def _check_empty(found: int, *, empty: bool) -> None:
    """Raise ``EmptyBodyError`` for a found table of no rows (*found* its count), unless *empty* takes one."""
    if not empty and not found:
        msg = "the body is a header and no rows"
        raise EmptyBodyError(msg)


# Each is shown, by help() and a repr, and pickled as the public module's that exports it.
_exported("flatread", Reader)
_exported("flatread.extend", frame_and_context)
