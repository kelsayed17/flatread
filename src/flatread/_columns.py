"""A row struct's fields as columns, their cells' text typed (numbers, flags, dates, periods), and a body's text.

A body is decoded, split into lines and its end checked here too, and a Python regex read to its meaning: in polars'
engine where it reads the regex alike, in Python's otherwise.
"""

import codecs
import datetime as dt
import functools
import operator
import re
import types
import typing
from collections.abc import Collection, Mapping, Sequence
from typing import Final, Literal

import msgspec
import polars as pl
import polars.selectors as cs

from flatread import _native
from flatread.errors import (
    EncodingError,
    LayoutError,
    ReadError,
    TruncatedFileError,
)
from flatread.fields import Flag, Format, Joined, Span

#: The NUL character, which no heading holds: what names a repeated heading's later columns apart (``%\x001``),
#: and the separator polars splits the lines of a body holding none on.
_NUL: Final = chr(0)
#: The unit separator (U+001F), which no heading holds: what joins a stacked header's cells, top to bottom (a group
#: over its labels), and what a long table calls a spacer column's header.
_UNIT: Final = chr(0x1F)


#: The polars type each field scalar is read as; a date or time is read as text, then parsed with its column's format.
_DTYPES: Final[Mapping[object, type[pl.DataType]]] = {
    str: pl.String,
    int: pl.Int64,
    float: pl.Float64,
    bool: pl.Boolean,
}


def _fields(row: type[msgspec.Struct]) -> list[msgspec.structs.FieldInfo]:
    """Return *row*'s fields, ``Annotated[T, ...] | None`` read as ``Annotated[T | None, ...]``, as msgspec reads it."""
    return [msgspec.structs.replace(field, type=_optional(field.type)) for field in msgspec.structs.fields(row)]


def _optional(annotation: object) -> object:
    """Return ``Annotated[T | None, *metadata]`` for ``Annotated[T, *metadata] | None``; any other annotation as is."""
    if not (isinstance(annotation, types.UnionType) or typing.get_origin(annotation) is typing.Union):
        return annotation
    arms = typing.get_args(annotation)
    annotated = [arm for arm in arms if typing.get_origin(arm) is typing.Annotated]
    if len(arms) != 2 or types.NoneType not in arms or len(annotated) != 1:  # noqa: PLR2004 (a type and None)
        return annotation
    base, *metadata = typing.get_args(annotated[0])
    return operator.getitem(typing.Annotated, (operator.or_(base, None), *metadata))  # a type known at run time alone


def _exported(module: str, *values: type | types.FunctionType) -> None:
    """Show each of *values* as the public *module*'s that exports it, in help(), a repr and a pickle: no private path.

    A class's own functions are named its module's too, or help() notes each as "from" the module that defines it. A
    type alias is no value of these: it keeps its own module, which Python 3.14 holds read-only, and help() shows it by
    its name alone.
    """
    for value in values:
        defined = value.__module__
        value.__module__ = module
        if not isinstance(value, type):
            continue
        if "__firstlineno__" in vars(value):  # a line of the module defining it: inspect then finds no wrong source
            delattr(value, "__firstlineno__")
        for member in vars(value).values():
            function = getattr(member, "__func__", member)  # a classmethod's or a staticmethod's function
            if isinstance(function, types.FunctionType) and function.__module__ == defined:
                function.__module__ = module


def _bare(annotation: object) -> object:
    """Return *annotation* without its ``Annotated`` metadata: ``float | None`` for ``Annotated[float | None, ...]``."""
    return typing.get_args(annotation)[0] if typing.get_origin(annotation) is typing.Annotated else annotation


def _base(annotation: object) -> object:
    """Return a field's type without its ``Annotated`` metadata, its ``None`` and its ``NewType``.

    ``float`` for ``Annotated[float | None, ...]``. A union of two types besides ``None`` raises ``LayoutError``: a
    column holds one.
    """
    annotation = _bare(annotation)
    if isinstance(annotation, types.UnionType) or typing.get_origin(annotation) is typing.Union:
        arms = [arm for arm in typing.get_args(annotation) if arm is not types.NoneType]
        if len(arms) != 1:
            msg = f"the type {annotation} is a union of {arms}, and a column holds one type"
            raise LayoutError(msg)
        (annotation,) = arms
    if isinstance(annotation, typing.NewType):
        return _base(annotation.__supertype__)
    return annotation


def _literal(annotation: object) -> tuple[object, ...] | None:
    """Return the values a field of type *annotation* takes where it is a ``Literal``'s, else ``None``."""
    base = _base(annotation)
    return typing.get_args(base) if typing.get_origin(base) is Literal else None


def _scalar_type(annotation: object) -> object:
    """Return a field's scalar: ``float`` for ``float | None``, a ``NewType``'s base, a ``Literal``'s values' type.

    A ``Literal`` is of whole numbers alone (``Literal[1, 2]``, an ``int``) or of text alone (``Literal["A", "B"]``, a
    ``str``); one of booleans, of both or of any other value raises ``LayoutError``.
    """
    base = _base(annotation)
    if (values := _literal(base)) is None:
        return base
    for scalar in (int, str):
        if all(type(value) is scalar for value in values):
            return scalar
    msg = f"the Literal {list(values)} is not of whole numbers alone nor of text alone, which a column reads"
    raise LayoutError(msg)


def _address(address: str) -> tuple[int, int]:
    """Return the sheet row (1-based) and column (``A`` is 0) of the cell Excel names *address* (``"I1"``)."""
    if (match := re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]*)", address)) is None:
        msg = f"{address!r} is no cell, as Excel names one (``I1``)"
        raise LayoutError(msg)
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - ord("A") + 1
    return int(match[2]), column - 1


def _check_above(above: int, header_row: int) -> None:
    """Refuse *above* rows heading a table's columns that do not fit over its header in row *header_row*."""
    if above and not 0 < above < header_row:
        msg = f"the {above} rows over the header do not fit above its row {header_row}"
        raise LayoutError(msg)


def _stacked(rows: Sequence[Sequence[str | None]]) -> list[str]:
    """Return each column's header from *rows*, those over the header then its own, U+001F between a column's cells.

    A cell over the header heads its own column and every column to its right with no cell of its own; an empty cell
    is ``None``.
    """
    stacked = []
    for row in rows[:-1]:
        filled = None
        stacked.append([filled := cell if cell is not None else filled for cell in row])
    return [_UNIT.join(cell or "" for cell in cells) for cells in zip(*stacked, rows[-1], strict=True)]


def _count(n: int, noun: str) -> str:
    """Return *n* of *noun* as a message writes it: ``1 field``, ``0 fields``, ``2 fields``."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _found(mask: pl.Series, row_one: int | pl.Series = 1) -> tuple[int, int] | None:
    """Return the place (from 0) where *mask* is first true and the number an error names its row by, or ``None``.

    *row_one* numbers the rows: the first row's number, the rest after it, or each row's own (a grid's, whose blank
    rows are skipped).
    """
    at = mask.arg_true()
    if not at.len():
        return None
    place = int(at[0])
    return place, place + row_one if isinstance(row_one, int) else int(row_one[place])


def _refused(wrong: pl.Series, cells: pl.Series, label: str, what: str, row_one: int | pl.Series | str = 1) -> None:
    """Raise ``ReadError`` for the first of *cells* where *wrong* holds, which is not *what*, naming where it stands.

    *row_one* numbers the rows, as :func:`_found` takes it; for a value no row of the file states, it is what states
    it (``the given values``, ``the part's name``), which the error names it by, with no row. *label* is its column's.
    """
    if (found := _found(wrong, 1 if isinstance(row_one, str) else row_one)) is None:
        return
    place, row = found
    if isinstance(row_one, str):
        msg = f"the {label!r} value {cells[place]!r} of {row_one} is not {what}"
        raise ReadError(msg, label=label)
    msg = f"the {label!r} cell {cells[place]!r} is not {what}: row {row}"
    raise ReadError(msg, row=row, label=label)


#: The scalars a column reads: a field of any other type has no column.
_SCALARS: Final = frozenset({str, int, float, bool, dt.date, dt.datetime, dt.time})


#: The scalars read by a ``Format`` (or a sheet's date or time cells): a date, a date and time, a time of day.
_MOMENTS: Final = frozenset({dt.date, dt.datetime, dt.time})


def _marker[T](metadata: Sequence[object], kind: type[T]) -> T | None:
    """Return a field's first *kind* marker among its ``Annotated`` *metadata*, or ``None``."""
    return next((meta for meta in metadata if isinstance(meta, kind)), None)


class Column(typing.NamedTuple):
    """A field's column as a reader lays it out: what a header rule, a shaper and a cleaner are handed.

    *field* is the struct field's name and *label* the header text that names its column; *scalar* the type a cell is
    read as (``str``, ``int``, ``float``, ``bool``, a date or time); *written* its ``Format``, *flag* its ``Flag``,
    *span* its ``Span``. *aliases* are its label's alternatives, the other words a header read by name writes it in;
    *joined* the second column of a field written across two (:class:`~flatread.fields.Joined`). A hook reads it and
    may return a copy (``column._replace(label=...)``); a reader never needs one built by hand.
    """

    field: str
    label: str
    scalar: object
    written: Format | None
    flag: Flag | None
    span: Span | None
    aliases: tuple[str, ...] = ()
    joined: Joined | None = None
    #: A :class:`~flatread.fields.Cell` field's cell: its sheet row (1-based) and column (``A`` is 0).
    cell: tuple[int, int] | None = None
    #: A ``Literal`` field's values, the only ones its cells hold.
    literal: tuple[object, ...] | None = None
    #: An :class:`~flatread.fields.Annotation` field's annotation type: a read of an SDMX series reads its text.
    annotation: str | None = None
    #: Whether the field holds a value on every row: it admits no ``None`` and has no default (a header rule's
    #: ``check`` reads it, as ``Headers`` refuses a header lacking one).
    required: bool = False


#: A directive writing a zone in the cell (``%z``, ``%:z``, ``%Z``), not a literal ``%`` before a ``z``.
_ZONE_DIRECTIVE: Final = re.compile(r"(?<!%)(?:%%)*%[#:]*[zZ]")
#: Python's ``%f``, not a literal ``%`` before an ``f``: six digits of a second, chrono's ``%6f`` (its ``%f`` is nine).
_FRACTION: Final = re.compile(r"(?<!%)((?:%%)*)%f")
#: The day :func:`_check_written`'s samples fall on, which a format of a date reads back.
_SAMPLE_DAY: Final = dt.date(2000, 1, 2)


def _chrono(written_as: str) -> str:
    """Return the format *written_as* as polars' chrono reads and writes it: ``%f`` six digits, as Python writes it."""
    return _FRACTION.sub(r"\1%6f", written_as)


def _check_written(name: str, dtype: pl.Date | pl.Datetime | pl.Time, written_as: str) -> None:
    """Refuse *written_as*, field *name*'s ``Format`` for *dtype*, where it is no format polars reads and writes it in.

    Asked of polars itself, on a sample of *dtype* with a fraction of a second: a date's format writing a time
    (``%H:%M``), a time of day's writing a year, a directive chrono lacks, and a format that does not read back the
    sample it writes, as exactly as a cell (``%M:%S``, a time of no hour), its date too (``%d %b``, which reads the
    year 1). A zone written in the cell (``%z``, ``%Z``) is refused too: polars reads ``%z`` as UTC whatever the
    field's zone, and ``%Z`` as no zone at all, so no such cell would be read as written.
    """
    what = "date" if dtype == pl.Date else "time of day" if dtype == pl.Time else "time"
    if _ZONE_DIRECTIVE.search(written_as):
        msg = (
            f"the field {name!r}'s Format {written_as!r} writes a zone in its cells, which no {what} is read in"
            " exactly: a file that writes its times in one zone names it in the Format's time_zone"
        )
        raise LayoutError(msg)
    if isinstance(dtype, pl.Datetime) and dtype.time_zone is not None:
        try:
            pl.Series([None], dtype=dtype)
        except pl.exceptions.PolarsError as e:
            msg = f"the field {name!r}'s Format names the zone {dtype.time_zone!r}, which is no zone polars knows"
            raise LayoutError(msg) from e
    zone = dtype.time_zone if isinstance(dtype, pl.Datetime) else None
    day = _SAMPLE_DAY
    sample = (
        pl.lit(day)
        if dtype == pl.Date
        else pl.time(3, 4, 5, 678_901)
        if dtype == pl.Time
        else pl.datetime(day.year, day.month, day.day, 3, 4, 5, 678_901, time_zone=zone)
    )
    chrono = _chrono(written_as)
    try:
        written = pl.select(sample.dt.strftime(chrono)).to_series()
        read = written.str.strptime(dtype, chrono, strict=False)
    except pl.exceptions.PolarsError as e:
        reason = str(e).partition("\n")[0]
        msg = f"the field {name!r}'s Format {written_as!r} is no {what} polars reads and writes: {reason}"
        raise LayoutError(msg) from e
    if read[0] is None or read.dt.strftime(chrono)[0] != written[0] or (dtype != pl.Time and read.dt.date()[0] != day):
        msg = f"the field {name!r}'s Format {written_as!r} does not read back the {what} it writes, {written[0]!r}"
        raise LayoutError(msg)


def _check_formats(name: str, scalar: object, written: Format) -> None:
    """Refuse a format of field *name*'s ``Format`` *written* that no *scalar* is written in, as ``Format`` says."""
    for written_as in (written.format, *written.alternatives):
        if scalar is dt.date and not _DAY.search(written_as):
            _period(written_as)  # refuses a directive a period is not written with
        elif written.end:
            msg = f"the field {name!r} is no period, so its Format {written_as!r} has no end"
            raise LayoutError(msg)
        elif "%q" in written_as:
            msg = f"the field {name!r} is no date, so its Format {written_as!r} writes no quarter"
            raise LayoutError(msg)
        else:
            _check_written(name, _temporal(scalar, written), written_as)


def _check_markers(column: Column) -> None:
    """Refuse a *column* whose type no column reads, or whose markers do not fit its type (a ``Flag`` on text)."""
    name, scalar, written = column.field, column.scalar, column.written
    if scalar not in _SCALARS:
        msg = f"the field {name!r} is a {getattr(scalar, '__name__', scalar)}, which no column reads"
        raise LayoutError(msg)
    if written is not None and scalar not in _MOMENTS:
        msg = f"the field {name!r} is no date or time, so it takes no Format"
        raise LayoutError(msg)
    if written is not None and written.time_zone is not None and scalar is not dt.datetime:
        msg = (
            f"the date field {name!r} has no time, so its Format takes no zone"
            if scalar is dt.date
            else f"the time-of-day field {name!r} has no date, so its Format takes no zone"
        )
        raise LayoutError(msg)
    if written is not None:
        _check_formats(name, scalar, written)
    if column.flag is not None and scalar is not bool:
        msg = f"the field {name!r} is no boolean, so it takes no Flag"
        raise LayoutError(msg)
    if column.flag is not None and column.flag.true == column.flag.false:
        msg = f"the field {name!r}'s Flag writes true and false both as {column.flag.true!r}, which tells neither apart"
        raise LayoutError(msg)
    if column.joined is not None and (written is None or column.span is not None):
        msg = f"the field {name!r} is Joined, so it is a date or time read by its Format, and has no Span"
        raise LayoutError(msg)


def _panicked(e: BaseException) -> bool:
    """Return whether *e* is a panic of a Rust extension's code (polars', the native core's): pyo3's ``PanicException``.

    Each extension built on pyo3 has its own ``PanicException`` class, a ``BaseException`` (``except Exception`` misses
    it), which none exports, so a panic is known by its class's name, whichever extension raised it.
    """
    return type(e).__name__ == "PanicException"


#: A number written with thousands separators: a group of one to three digits, then groups of three.
_THOUSANDS: Final = r"^[+-]?[0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?$"


#: A boolean as XML Schema writes it, and a fixed-width file without a ``Flag``.
_BOOLEANS: Final = {"true": True, "false": False}


def _typed(column: Column, text: pl.Series, row_one: int | pl.Series | str = 1) -> pl.Series:
    """Return *column*'s values from its cells' *text*, strictly, refusing one that is not its type, naming its row.

    *row_one* numbers the rows, or says what states a value no row does, as :func:`_refused` takes it. Each error
    names *column*'s label.
    """
    if column.written is not None:
        dtype = _temporal(column.scalar, column.written)
        return _moment(text.alias(column.label), dtype, column.written, row_one).alias(column.field)
    if column.scalar is str:
        return text.alias(column.field)
    if column.flag is not None:
        return _flagged(text.alias(column.label), column.flag, row_one).alias(column.field)
    if column.scalar is bool:
        values = text.replace_strict(_BOOLEANS, default=None, return_dtype=pl.Boolean)
        what = "true or false"
    else:
        values = text.str.strip_chars().cast(_DTYPES[column.scalar], strict=False)
        what = "whole number" if column.scalar is int else "number"
    _refused(text.is_not_null() & values.is_null(), text, column.label, f"a {what}", row_one)
    return values.alias(column.field)


def _second(field: str) -> str:
    """Return the name a reader gives the second column of *field*, a field written across two (``Joined``)."""
    return f"{field}+"


def _parts(column: Column) -> list[Column]:
    """Return the columns *column*'s field is read from: itself, or a ``Joined`` field's two, each read as text."""
    if column.joined is None:
        return [column]
    first = column._replace(scalar=str, written=None, joined=None)
    return [first, Column(_second(column.field), column.joined.label, str, None, None, None)]


def _decoded(body: bytes, encodings: Sequence[str], *, lossy: bool = False) -> str:
    """Return *body* as text in the first of *encodings* that decodes it, or raise ``ReadError``.

    UTF-16, whatever its spelling (``"UTF-16"``, ``"utf_16"``, ``"U16"``: its codec's name), decodes only a body opening
    with its byte-order mark. With *lossy*, a byte the last encoding does not decode is U+FFFD.
    """
    tried = [
        encoding
        for encoding in encodings
        if codecs.lookup(encoding).name != "utf-16" or body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    ]
    error = None
    for encoding in tried:
        try:
            return body.decode(encoding)
        except UnicodeDecodeError as e:
            error = e
    if lossy and tried:
        return body.decode(tried[-1], errors="replace")
    msg = f"the body is not {' or '.join(encodings)}: {error}"
    raise EncodingError(msg)


def _lines(body: bytes) -> pl.Series:
    """Return *body*'s lines as text, line endings and a byte order mark off: a NUL is a character of its line.

    A line ends at LF or CRLF, and a CR closing the body ends its last line; a blank line is an empty line. polars'
    reader splits a body holding no NUL on one (a thread a core, the fastest), and the native splitter one that holds
    one: they split alike, but for a body past 4 GiB, which the native splitter refuses (``ReadError``). No line is
    made a Python string, as ``decode`` and ``split`` would make each one.
    """
    if _NUL.encode() not in body:
        try:
            lines = pl.read_csv(body, has_header=False, separator=_NUL, quote_char=None, schema={"line": pl.String})
        except pl.exceptions.PolarsError as e:
            msg = f"the body is not UTF-8: {e}"
            raise EncodingError(msg) from e
        return lines["line"].fill_null("")
    body = body.removeprefix(codecs.BOM_UTF8)
    try:
        # LF as the separator splits no line: a line break ends the row before a separator splits it.
        lines = pl.DataFrame(_native.split_csv(body, "\n", None, False))["raw"]  # noqa: FBT003 (no quote to be strict on)
    except UnicodeDecodeError as e:
        msg = f"the body is not UTF-8: {e}"
        raise EncodingError(msg) from e
    except _native.SplitError as e:  # a body past the 4 GiB a split reaches, refused unread
        raise ReadError(e.args[0]) from e
    if body.endswith(b"\r"):  # a CR the splitter reads as the last line's text
        lines = pl.concat([lines.head(-1), lines.tail(1).str.strip_suffix("\r")])
    return lines


def _flagged(cells: pl.Series, flag: Flag, row_one: int | pl.Series | str = 1) -> pl.Series:
    """Read *cells* as booleans by *flag*'s words, refusing a cell that is neither, named as *row_one* says."""
    values = cells.replace_strict({flag.true: True, flag.false: False}, default=None, return_dtype=pl.Boolean)
    _refused(cells.is_not_null() & values.is_null(), cells, cells.name, f"{flag.true!r} or {flag.false!r}", row_one)
    return values


def _temporal(scalar: object, written: Format | None) -> pl.Date | pl.Datetime | pl.Time:
    """Return the polars type a date or time field reads as: a date, a time of day, or a time, aware in its zone."""
    if scalar is dt.date:
        return pl.Date()
    if scalar is dt.time:
        return pl.Time()
    return pl.Datetime("us", written.time_zone if written is not None else None)


def _stored_moments(moments: pl.Series, dtype: pl.DataType | type[pl.DataType]) -> pl.Series:
    """Return a sheet's moment cells, *moments*, as a field of *dtype* reads them: a date, a time of day, or a time.

    A cell writes its wall time with no zone, so a field's zone (its ``Format``'s) is the zone it is in, as a text
    cell's is; one that is no one moment there (a local time a clock change skips or repeats) raises ``ReadError``.
    """
    if dtype == pl.Date:
        return moments.dt.date()
    if dtype == pl.Time:
        return moments.dt.time()
    if (zone := getattr(dtype, "time_zone", None)) is None:
        return moments
    try:
        return moments.dt.replace_time_zone(zone)
    except pl.exceptions.PolarsError as e:
        msg = f"the {moments.name.partition(_NUL)[0]!r} column holds a time that is no one moment in its zone: {e}"
        raise ReadError(msg) from e


#: The one year polars' chrono reads a two-digit year as otherwise than ``strptime``: ``69``, 2069 for 1969.
_CHRONO_MISREAD: Final = 2069
#: A two-digit year's directive, not a literal ``%`` before a ``y``.
_TWO_DIGIT_YEAR: Final = re.compile(r"(?<!%)(?:%%)*%y")


def _strptime(cells: pl.Series, dtype: pl.Date | pl.Datetime | pl.Time, written_as: str) -> pl.Series:
    """Parse *cells* as *dtype* written *written_as*, a cell written otherwise null.

    A two-digit year (``%y``) is read as ``strptime`` reads it, ``69`` to ``99`` the 1900s and the rest the 2000s:
    polars' chrono reads ``69`` as 2069, the one year it reads otherwise, so that year is moved back a century.
    """
    try:
        values = cells.str.strptime(dtype, _chrono(written_as), strict=False)
        if dtype != pl.Time and _TWO_DIGIT_YEAR.search(written_as):
            # shortcut: a weekday (%a) is checked by chrono against 2069's calendar, so a 1969 cell writing one
            # is refused; read the year from the cell's text instead once a file writes both.
            misread = pl.first().dt.year() == _CHRONO_MISREAD
            century = pl.when(misread).then(pl.lit("-100y")).otherwise(pl.lit("0y"))
            values = values.to_frame().select(pl.first().dt.offset_by(century)).to_series()
    except pl.exceptions.PolarsError as e:  # a local time a zone's clock change skips or repeats
        msg = f"the {cells.name!r} column holds a time that is no one moment in its zone: {e}"
        raise ReadError(msg) from e
    return values


#: A directive writing a day: a date format without one writes a period (a year, a month, a quarter).
_DAY: Final = re.compile(r"%-?[dej]")


#: strptime's two-digit years: from this one to 99 the 1900s, below it the 2000s.
_TWO_DIGIT_PIVOT: Final = 69


_MONTH_NAMES: Final = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


_FULL_MONTH_NAMES: Final = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip


#: Each month's number, by its name or its abbreviation.
_MONTHS: Final = {
    **{name: n for n, name in enumerate(_MONTH_NAMES, 1)},
    **{name: n for n, name in enumerate(_FULL_MONTH_NAMES, 1)},
}


#: The directives a period is written with, each a group of the pattern it reads by.
_PERIOD_PARTS: Final = {
    "%Y": "(?<year>[0-9]{4})",
    "%y": "(?<yy>[0-9]{2})",
    "%m": "(?<month>0[1-9]|1[0-2])",
    "%-m": "(?<month>1[0-2]|[1-9])",
    "%b": f"(?<name>{'|'.join(_MONTH_NAMES)})",
    "%B": f"(?<name>{'|'.join(_FULL_MONTH_NAMES)})",
    "%q": "(?<quarter>[1-4])",
}


def _period(written_as: str) -> str:
    """Return the pattern a period written *written_as* fullmatches, or raise LayoutError for a format it is not.

    polars reads no month written without its day unless padded, and no quarter: a period is read by its pattern.
    """
    parts = re.split(r"(%-?.)", written_as)
    directives = parts[1::2]
    years = [directive for directive in directives if directive in {"%Y", "%y"}]
    months = [directive for directive in directives if directive not in {"%Y", "%y"}]
    if not ({*directives} <= _PERIOD_PARTS.keys() and len(years) == 1 and len(months) <= 1):
        msg = (
            f"the date format {written_as!r} writes no day, so it writes a period: %Y (or %y) and at most one of"
            " %m, %-m, %b, %B or %q, besides literal text"
        )
        raise LayoutError(msg)
    return "".join(_PERIOD_PARTS[part] if n % 2 else re.escape(part) for n, part in enumerate(parts))


def _read_period(cells: pl.Series, written_as: str, *, end: bool = False) -> pl.Series:
    """Parse *cells* as periods written *written_as*: each one's first day, or its last at its *end*; else null."""
    pattern = _period(written_as)
    parts = cells.to_frame().select(pl.first().str.extract_groups(f"^{pattern}$").struct.unnest())
    months = 1
    if "month" in parts.columns:
        month = pl.col("month").cast(pl.Int8)
    elif "name" in parts.columns:
        month = pl.col("name").replace_strict(_MONTHS, return_dtype=pl.Int8)
    elif "quarter" in parts.columns:
        month, months = (pl.col("quarter").cast(pl.Int8) - 1) * 3 + 1, 3
    else:
        month, months = pl.lit(1, pl.Int8), 12
    if "year" in parts.columns:
        year = pl.col("year").cast(pl.Int32)
    else:
        short = pl.col("yy").cast(pl.Int32)
        year = pl.when(short >= _TWO_DIGIT_PIVOT).then(short + 1900).otherwise(short + 2000)
    first = pl.date(year, month, 1)
    return parts.select(first.dt.offset_by(f"{months - 1}mo").dt.month_end() if end else first).to_series()


def _moment(
    cells: pl.Series,
    dtype: pl.Date | pl.Datetime | pl.Time,
    written: Format,
    row_one: int | pl.Series | str = 1,
    *,
    nulls: Collection[str] | None = None,
) -> pl.Series:
    """Parse *cells* as *dtype* by *written*, refusing a cell that is not its value written in one of its formats.

    A cell must be what a format writes for its value: polars' ``%Y`` takes one to four digits (``01/08/71`` is the
    year 71) and ``%m`` one or two, and a day that does not exist (``02/30/2026``), or a year no date of Python's is in
    (0, or one past 9999, which polars reads with its sign: ``+10000``), is no date. A date's format with no
    day writes a period, read as its first day by the pattern :func:`_period` gives it (``%YQ%q`` is ``2026Q1``,
    ``%Ym%-m`` ``2011m9``). A two-digit year, ``%y``, is read as ``strptime`` reads it (``69`` to ``99`` the 1900s,
    the rest the 2000s), a period's as a date's. A cell takes the first of the formats it is written in. A time in a
    zone is read as an aware time in it, and written back in it. A refused cell is named as *row_one* says
    (:func:`_refused`).

    *nulls*, where given, are a text table's words for no value, *cells* its cells as written: one blank, or one of
    them, holds none, as the engine blanks a date field's cells. The native core reads the formats it can
    (:func:`_native_moments`), polars the rest, each cell alike.
    """
    formats = (written.format, *written.alternatives)
    periods = [dtype == pl.Date and not _DAY.search(written_as) for written_as in formats]
    read = _native_moments(cells, dtype, written, periods, nulls)
    if read is None:
        read = _polars_moments(cells if nulls is None else _blank(cells, nulls), dtype, written, periods)
    values, wrong = read
    what = "date" if dtype == pl.Date else "time of day" if dtype == pl.Time else "time"
    _refused(wrong, cells, cells.name, f"a {what} written {' or '.join(formats)}", row_one)
    return values.alias(cells.name)


def _native_parts(written: Format, periods: Sequence[bool]) -> list[tuple[list[str], bool]] | None:
    """Return *written*'s formats as the native core takes them, or ``None`` for a time in a zone, polars' to read.

    Each is its literal text and directives in turn, and whether it writes a period. A format no period is written in
    raises ``LayoutError`` (:func:`_period`), as polars' read of it does.
    """
    if written.time_zone is not None:
        return None
    formats = (written.format, *written.alternatives)
    for written_as, period in zip(formats, periods, strict=True):
        if period:
            _period(written_as)
    return [(re.split(r"(%-?.)", written_as), period) for written_as, period in zip(formats, periods, strict=True)]


def _moment_kind(dtype: pl.DataType) -> str:
    return "date" if dtype == pl.Date else "time" if dtype == pl.Time else "datetime"


def _reads_natively(written: Format, dtype: pl.DataType) -> bool:
    """Whether the native core reads a column of *dtype* by *written* (``rust/moments.rs``), whatever its cells."""
    periods = [
        dtype == pl.Date and not _DAY.search(written_as) for written_as in (written.format, *written.alternatives)
    ]
    parts = _native_parts(written, periods)
    return parts is not None and _native.reads_moments(parts, _moment_kind(dtype))


def _blank(cells: pl.Series, nulls: Collection[str]) -> pl.Series:
    """Return a text table's *cells* with each one blank, or one of *nulls*, no value (the engine's ``_blanked``)."""
    blanked = cells.to_frame().select(pl.when(pl.first().str.strip_chars() != "").then(pl.first())).to_series()
    return blanked.replace(list(dict.fromkeys(["", *nulls])), None)  # polars' replace takes no word twice


def _native_moments(
    cells: pl.Series,
    dtype: pl.DataType,
    written: Format,
    periods: Sequence[bool],
    nulls: Collection[str] | None = None,
) -> tuple[pl.Series, pl.Series] | None:
    """Return *cells* read as :func:`_polars_moments` reads them, by the native core, a thread a core past 50,000 cells.

    ``None`` where polars must read them: a time in a zone, a directive the core does not read (``%j``, ``%e``,
    ``%I``, ...), or a leap second, which the core leaves to polars.
    """
    if (parts := _native_parts(written, periods)) is None:
        return None
    # By place: Arrow's C schema names a column by a C string, which a repeated heading's NUL would end.
    frame, kind = cells.alias("0").to_frame(), _moment_kind(dtype)
    stream = _native.read_moments(frame, parts, kind, written.end, None if nulls is None else list(nulls))
    if stream is None:
        return None
    read = pl.DataFrame(stream).rechunk()
    return read["value"], read["wrong"]


def _polars_moments(
    cells: pl.Series, dtype: pl.Date | pl.Datetime | pl.Time, written: Format, periods: Sequence[bool]
) -> tuple[pl.Series, pl.Series]:
    """Return *cells* read as :func:`_moment` reads them, in polars: the values, and whether each is one none reads."""
    formats = (written.format, *written.alternatives)
    parsed = [
        _read_period(cells, written_as, end=written.end) if period else _strptime(cells, dtype, written_as)
        for written_as, period in zip(formats, periods, strict=True)
    ]
    # A period's pattern matches only its exact text, its year's four digits 0000 too; any other cell must be what
    # strftime writes for its value, and polars reads the year 0 and years past 9999 (+10000): no date of Python's is
    # in either.
    exact = [
        (values.is_not_null() & values.dt.year().is_between(dt.MINYEAR, dt.MAXYEAR)).fill_null(value=False)
        if period
        else (
            values.is_not_null()
            & (dtype == pl.Time or values.dt.year().is_between(dt.MINYEAR, dt.MAXYEAR))
            & (values.dt.strftime(_chrono(written_as)) == cells)
        ).fill_null(value=False)
        for values, written_as, period in zip(parsed, formats, periods, strict=True)
    ]
    wrong = cells.is_not_null() & ~pl.select(pl.any_horizontal(exact)).to_series()
    taken = (pl.when(ok).then(values) for values, ok in zip(parsed, exact, strict=True))
    return pl.select(pl.coalesce(taken)).to_series(), wrong


def _check_ending(body: bytes, *, final_line_ending: bool) -> None:
    """Refuse a body whose end is not the file's: one cut at a row boundary reads whole otherwise."""
    if body.endswith((b"\n", b"\r")) != final_line_ending:
        written = "always ends its last line" if final_line_ending else "never ends its last line"
        msg = f"the body's end is not the file's, which {written} with a line ending: it was cut"
        raise TruncatedFileError(msg)
    # A body of CRLF lines that ends in a CR alone was cut between the two (a CR-ended body is one line ending each).
    if body.endswith(b"\r") and b"\r\n" in body:
        msg = "the body ends inside its last CRLF line ending, between the CR and the LF: it was cut"
        raise TruncatedFileError(msg)


#: Python's ``\s`` in polars' engine, the whitespace ``str.isspace`` and ``str.strip`` read: polars' ``\s`` and the
#: four information separators (U+001C to U+001F), which only Python's holds.
_SPACE: Final = r"\s\x1C-\x1F"
#: A line of whitespace alone, as ``str.strip`` reads it.
_BLANK: Final = rf"\A[{_SPACE}]*\z"
#: A quantifier as Python reads one (``*``, ``{2}``, ``{,3}``, ``{1,}``), and its lazy ``?`` or possessive ``+``: any
#: other brace is a literal.
_QUANTIFIER: Final = re.compile(r"(?:([*+?])|\{(?!\})([0-9]*)(?:(,)([0-9]*))?\})([?+]?)")
#: The hexadecimal digits each of Python's code point escapes takes, which polars' engine reads alike.
_CODE_POINTS: Final = {"x": 2, "u": 4, "U": 8}
#: What polars' ``\d``, ``\w`` and ``\b`` may read otherwise than Python's, by Unicode's tables of another version
#: (U+00B2, a combining accent): every character but ASCII.
_UNICODE: Final = r"\x{80}-\x{10FFFF}"
#: An anchor or a word boundary in a regex :func:`_translated` writes, where a ``^`` that opens no class is one and a
#: literal is its code point: what may let a pattern match an empty text beside others, matching no empty text alone.
_ASSERTIONS: Final = re.compile(r"(?<!\[)\^|\$|\\[AbBz]")


def _fullmatch_all(pattern: re.Pattern[str], texts: pl.Series) -> pl.Series:
    """Return whether each of *texts* fullmatches *pattern*, as Python's ``re`` reads it (null where a text is null).

    polars' engine reads them all at once where it reads the pattern on them as Python's does (:func:`_polars_lines`),
    and Python's reads them one by one otherwise.
    """
    if (regexes := _polars_lines([pattern], texts)) is not None:
        return _at_once(texts, pl.first().str.contains(_whole(regexes[0])))
    found = [None if text is None else pattern.fullmatch(text) is not None for text in texts.to_list()]
    return pl.Series(found, dtype=pl.Boolean)


def _search_all(pattern: re.Pattern[str], texts: pl.Series) -> pl.Series:
    """Return whether *pattern* is found in each of *texts*, as Python's ``re.search`` finds it (null for a null text).

    In polars' engine or Python's, as :func:`_fullmatch_all` reads them.
    """
    if (regexes := _polars_lines([pattern], texts)) is not None:
        return _at_once(texts, pl.first().str.contains(regexes[0]))
    found = [None if text is None else pattern.search(text) is not None for text in texts.to_list()]
    return pl.Series(found, dtype=pl.Boolean)


def _find_all(pattern: re.Pattern[str], texts: pl.Series) -> pl.Expr | pl.Series:
    """Return each match of *pattern* in each of *texts*, as Python's ``finditer`` finds them (null for a null text).

    polars' engine's are an expression of the column *texts* is, by its name, for its frame to read beside its others
    (a frame reads its columns in parallel); Python's a Series of that name. Python's reads them where it reads the
    other texts (:func:`_fullmatch_all`), and for a pattern that may match an empty text (one that matches ``""``, an
    anchor's or a word boundary's): polars' engine finds no empty match where the match before it ends, and Python's
    does.
    """
    regexes = _polars_lines([pattern], texts)
    if regexes is not None and pattern.fullmatch("") is None and _ASSERTIONS.search(regexes[0]) is None:
        return cs.by_name(texts.name).str.extract_all(regexes[0])
    found = [None if text is None else [match.group() for match in pattern.finditer(text)] for text in texts.to_list()]
    return pl.Series(texts.name, found, dtype=pl.List(pl.String))


def _polars_lines(patterns: Sequence[re.Pattern[str]], lines: pl.Series) -> list[str] | None:
    """Return each of *patterns* as polars' engine reads it on *lines* to Python's meaning (:func:`_translated`).

    ``None`` where it might read one of them otherwise than Python's on any of *lines*, for Python's to read the lines
    one by one.
    """
    found = [regex for pattern in patterns if (regex := _translated(pattern)) is not None]
    if len(found) < len(patterns):
        return None
    unsafe = {held for _, held in found if held is not None}
    if any(_at_once(lines, pl.first().str.contains(held).any()).item() for held in unsafe):
        return None
    return [regex for regex, _ in found]


def _at_once(texts: pl.Series, expression: pl.Expr) -> pl.Series:
    """Return *expression* of *texts*, read by polars' lazy engine.

    It reads a column in pieces, in parallel, where a Series' own methods read it in one: a regex's search several times
    as fast on a large column, given the cores.
    """
    return texts.to_frame().lazy().select(expression).collect().to_series()


def _whole(regex: str) -> str:
    """Return a regex of polars' engine that fullmatches a text where *regex* does, its whole match its first group.

    polars' ``extract_groups`` names that group ``"1"``: a text that fullmatches holds it, though every named group is
    null.
    """
    return rf"\A({regex})\z"


@functools.lru_cache(maxsize=256)
def _translated(pattern: re.Pattern[str]) -> tuple[str, str | None] | None:
    r"""Return *pattern* as polars' engine reads it to Python's meaning, a match and its groups alike, where it does.

    Each literal is written as its code point, so polars' engine reads it as Python's does where it would read the text
    otherwise (``[[a]]``, ``[a&&b]``, ``\<``, ``x{1, 2}``, each Python's literals), and ``\s`` as Python's. And a regex
    of what a text must not hold for the two to agree (``None`` where any text reads alike): polars' ``\d``, ``\w`` and
    ``\b`` agree on ASCII alone, and Python's ``$`` matches before a last LF too. ``None`` for a pattern the two may
    read apart on any text: one of a flag, a look-around, a reference or a possessive repeat, which polars' engine
    lacks, or a group under a quantifier but ``?``, which the two capture apart (``(?P<x>a|)*``). The 256 patterns read
    last are kept, each read once.
    """
    if pattern.flags != re.UNICODE:
        return None
    text, written, unsafe = pattern.pattern, list[str](), set[str]()
    captures: list[bool] = [False]  # whether each group open, the pattern itself first, holds a capturing group
    at, closed = 0, False  # closed: whether the item before is a group holding one
    while at < len(text):
        quantifier, held = _QUANTIFIER.match(text, at), False
        if quantifier is not None:
            sign, low, comma, high, suffix = quantifier.groups()
            if suffix == "+" or (closed and sign != "?"):
                return None
            found = ((sign or f"{{{low or 0}{comma or ''}{high or ''}}}") + suffix, quantifier.end())
        elif text[at] == ")":
            held = captures.pop()
            captures[-1] = captures[-1] or held
            found = (")", at + 1)
        elif text[at] == "(":
            captures.append(not text.startswith("(?:", at))
            found = _polars_group(text, at)
        else:
            found = _polars_atom(text, at, unsafe)
        if found is None:
            return None
        written.append(found[0])
        at, closed = found[1], held
    regex = "".join(written)
    try:
        pl.Series([""], dtype=pl.String).str.contains(regex)
    except pl.exceptions.PolarsError:  # a group's name, or a repeat past the size, polars' engine refuses
        return None
    return regex, f"[{''.join(sorted(unsafe))}]" if unsafe else None


def _polars_group(text: str, at: int) -> tuple[str, int] | None:
    """Return the group opening at *text*'s *at* as polars' engine reads it, and where its pattern starts.

    A group capturing, named or not, or one that does not; ``None`` for a look-around, a flag, a comment or a reference.
    """
    if text.startswith("(?P<", at):
        end = text.index(">", at) + 1
        return text[at:end], end
    if text.startswith("(?:", at):
        return "(?:", at + 3
    return None if text.startswith("(?", at) else ("(", at + 1)


def _polars_atom(text: str, at: int, unsafe: set[str]) -> tuple[str, int] | None:
    """Return the item at *text*'s *at*, out of a class, as polars' engine reads it to Python's meaning, and its end.

    An escape, a class, an anchor, a bar, a dot or a literal. *unsafe* takes what a line must not hold for the two to
    read it alike.
    """
    char = text[at]
    if char == "\\":
        return _polars_escape(text, at, unsafe, in_class=False)
    if char == "[":
        return _polars_class(text, at, unsafe)
    if char == "$":  # Python's matches before a last LF too
        unsafe.add(r"\n")
    return (char if char in "^$|." else _code_point(char)), at + 1


def _polars_escape(text: str, at: int, unsafe: set[str], *, in_class: bool) -> tuple[str, int] | None:
    r"""Return the escape at *text*'s *at* as polars' engine reads it to Python's meaning, and where it ends.

    ``None`` for an octal escape, a group's number or a character's name (``\N{...}``). *unsafe* takes what a line
    must not hold for the two to read it alike.
    """
    char = text[at + 1]
    end = at + 2 + _CODE_POINTS.get(char, 0)
    if char == "b" and in_class:  # a backspace
        written = _code_point("\b")
    elif char == "s":
        written = _SPACE if in_class else f"[{_SPACE}]"
    elif char == "S":
        written = f"[^{_SPACE}]"
    elif char == "Z":  # the end, as \z is
        written = r"\z"
    elif char in "dDwWbB":
        unsafe.add(_UNICODE)
        written = text[at:end]
    elif char in "Aafnrtvz" or char in _CODE_POINTS:  # each read alike
        written = text[at:end]
    elif char.isascii() and char.isalnum():
        return None
    else:
        written = _code_point(char)
    return written, end


def _polars_class(text: str, at: int, unsafe: set[str]) -> tuple[str, int] | None:
    """Return the class opening at *text*'s *at* as polars' engine reads it to Python's meaning, and where it ends.

    By Python's rules: a ``]`` first is a literal, as a ``-`` first or last is, and a range joins two literals.
    """
    written, at = ("[^", at + 2) if text.startswith("[^", at) else ("[", at + 1)
    first = True
    while first or text[at] != "]":
        if (low := _polars_member(text, at, unsafe)) is None:
            return None
        item, at = low
        if text[at] == "-" and text[at + 1] != "]":
            if (high := _polars_member(text, at + 1, unsafe)) is None:
                return None
            item, at = f"{item}-{high[0]}", high[1]
        written, first = written + item, False
    return f"{written}]", at + 1


def _polars_member(text: str, at: int, unsafe: set[str]) -> tuple[str, int] | None:
    """Return the class's item at *text*'s *at*, a literal or an escape, as polars' engine reads it, and its end."""
    if text[at] == "\\":
        return _polars_escape(text, at, unsafe, in_class=True)
    return _code_point(text[at]), at + 1


def _code_point(char: str) -> str:
    """Return *char* written as polars' engine reads it as itself, in a class or out: its code point."""
    return f"\\x{{{ord(char):X}}}"


# Each is shown, by help() and a repr, and pickled as the public module's that exports it.
_exported("flatread.extend", Column)
