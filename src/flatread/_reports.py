"""Reports: a file of text lines laid out for a page, its rows among titles, headers, notes and rules.

:class:`Text` reads the file as its lines, each line one cell. :class:`Report` reads the table among them, each line
of one kind: a row, the column header's, or framing around and between the rows, which may state a field for the rows
below. :class:`Keyed` reads a report's rows long, a row per key: a run of value cells for each key its
header line names. A format's own report subclasses :class:`Report` and checks more in :meth:`Report.check_lines` (a
total line against the rows above it).
"""

import dataclasses
import functools
import re
import typing
from collections.abc import Sequence

import polars as pl
import polars.selectors as cs

from flatread._columns import (
    _BLANK,
    _NUL,
    Column,
    _at_once,
    _check_ending,
    _count,
    _exported,
    _find_all,
    _lines,
    _polars_lines,
    _translated,
)
from flatread._model import (
    Grid,
    Lines,
    ReadContext,
    Stages,
    Stream,
    Table,
    _check_settings,
    _freeze,
)
from flatread.errors import (
    EmptyBodyError,
    LayoutError,
    RaggedRowError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)

__all__ = ["Keyed", "Report", "Text"]


@dataclasses.dataclass(frozen=True, kw_only=True)
class Text:
    r"""A file of text lines, each line one cell (its raw text too), numbered from 1.

    A line ends at ``\n`` or ``\r\n``, and with *universal_newlines* at a lone ``\r`` too, as Python's universal
    newlines end one; any other character is its line's (a form feed, a NUL, U+2028), where ``str.splitlines`` would
    break at some. The body is UTF-8, a byte-order mark off, or raises ``EncodingError``: a legacy encoding is
    :class:`Transcoded`'s to read. *final_line_ending* is
    :class:`Csv`'s. An empty body, or one of whitespace alone, raises. *blank_rows* is what a blank line inside the
    table is, as :class:`Csv`'s is: ``"refuse"`` raises ``ReadError``, naming its line; ``"drop"`` reads no row;
    ``"keep"`` a row of no values, or under :class:`Report`, a line its patterns read. A blank line is an empty one, as
    every finder but :class:`Report` reads it (a line of spaces is a row, its cell no value); under :class:`Report` it
    is one of whitespace alone, as a printed report's is.
    """

    universal_newlines: bool = False
    final_line_ending: bool | None = None
    blank_rows: typing.Literal["refuse", "drop", "keep"] = "refuse"

    def grid(self, stream: Stream, read: ReadContext) -> Lines:
        """Return the file's lines, each one cell."""
        del read
        body = stream.read()
        if not body.strip():
            msg = "the body is empty"
            raise EmptyBodyError(msg)
        if self.final_line_ending is not None:
            _check_ending(body, final_line_ending=self.final_line_ending)
        lines = _lines(body).alias("raw")
        if self.universal_newlines:
            lines = lines.str.split("\r").explode()
        return Lines(
            cells=pl.DataFrame({"0": lines}),
            widths=pl.repeat(1, lines.len(), dtype=pl.Int64, eager=True).alias("width"),
            raw=lines,
            numbers=pl.int_range(1, lines.len() + 1, dtype=pl.Int64, eager=True).alias("number"),
            blank_rows=self.blank_rows,
        )


@dataclasses.dataclass(frozen=True, kw_only=True)
class Report:
    """A table laid out for a page, not a parser: its rows among titles, headers, page headings, notes and rules.

    Each line is of one kind, a regex its whole raw text matches: *line*, a row's, whose named groups are its fields'
    cells (a group named for each field); *header_lines*, the column header's lines, which must stand in order above
    the first row (a header split over lines); and *framing*, one per kind of line around and between the rows. Header
    and framing lines are dropped, at any place (a page writes its header again). A framing group named for a field
    states it for every row below, until a line states it again: a title's date, written once; a section's name. A
    blank line is one of whitespace alone, as a printed report's is, where every other finder's is an empty line (a
    one-column CSV's line of spaces is that text). It is what its format's ``blank_rows`` says: ``"refuse"``, the
    default, raises, naming it; ``"drop"`` skips it (``Text(blank_rows="drop")``, for a report laid out with blank
    lines); ``"keep"`` reads it as any other line, for the patterns to match. Any other line raises, naming it, as does
    a report whose last line that is not blank is not *last_line* (one cut short), when the format names one.
    *preamble* drops every line above the first run of the header's lines, whatever it holds.
    A report of no rows is refused unless the reader takes a table of none (one that prints ``NO DATA``). A group that
    names no field the cells hold, or a field both a row's cell and its framing's, raises ``LayoutError`` when the
    reader is built.

    A format checks more by subclassing it: :meth:`check_lines` is handed every line read, its number and its kind's
    match (a total line against the rows above it).
    """

    line: re.Pattern[str] = dataclasses.field(kw_only=False)
    header_lines: Sequence[re.Pattern[str]] = ()
    framing: Sequence[re.Pattern[str]] = ()
    last_line: re.Pattern[str] | None = None
    preamble: bool = False
    stated: typing.ClassVar[frozenset[str]] = frozenset()
    vouches: typing.ClassVar[bool] = False

    def __post_init__(self) -> None:
        _freeze(self)
        patterns = [self.line, *self.header_lines, *self.framing, *([] if self.last_line is None else [self.last_line])]
        if not all(isinstance(pattern, re.Pattern) and isinstance(pattern.pattern, str) for pattern in patterns):
            msg = "a Report's lines are regexes compiled from str: its line, header_lines, framing and last_line"
            raise LayoutError(msg)
        if self.preamble and not self.header_lines:
            msg = "a Report's preamble ends at its header's lines, and it names none"
            raise LayoutError(msg)

    @property
    def kinds(self) -> list[re.Pattern[str]]:
        """The kinds of line that are not a row's: the header's, the framing's and the last line."""
        return [*self.header_lines, *self.framing, *(() if self.last_line is None else (self.last_line,))]

    def check(self, columns: Sequence[Column], stages: Stages) -> None:
        """Raise ``LayoutError`` for a group that names none of *columns*' fields, or a field of both kinds of group."""
        del stages
        cells, stated = self._groups()
        if stray := (cells | stated) - {column.field for column in columns}:
            msg = f"the report's groups {sorted(stray)} name no field of the row read from its cells"
            raise LayoutError(msg)
        if both := cells & stated:
            msg = f"the fields {sorted(both)} are both a row's cells and stated by its framing"
            raise LayoutError(msg)

    def _groups(self) -> tuple[set[str], set[str]]:
        """Return the fields a row's groups name, and those its other lines' groups state."""
        return set(self.line.groupindex), {name for kind in self.kinds for name in kind.groupindex}

    def find(self, grid: Grid, read: ReadContext) -> Table:
        """Return the report's rows, each its cells and the fields stated above it, under the struct's labels.

        polars' engine reads every line at once, every kind in one pass, where it reads each pattern on them as Python's
        does, and Python's reads them one by one otherwise, as :meth:`rows` does (a pattern of a flag or a look-around,
        a format's own ``rows``): the two read each line alike.
        """
        columns = self._written(read)
        if (table := self._found(grid, read, columns)) is not None:
            return table
        lines = grid.raw.to_list()
        numbers = grid.numbers.to_list()
        if self.last_line is not None:
            _check_end(self.last_line, next((line for line in reversed(lines) if line.strip()), ""))
        first = self._first(lines)
        records, matched = self.rows(*_blank_lines(lines[first:], numbers[first:], grid.blank_rows))
        if not records and not read.empty:
            msg = "the report holds no rows"
            raise EmptyBodyError(msg)
        self.check_lines(matched)
        cells = pl.DataFrame(
            [[record.get(column.field) for column in columns] for record, _ in records],
            schema={column.label: pl.String for column in columns},
            orient="row",
        )
        return Table(cells, pl.Series("number", [number for _, number in records], pl.Int64))

    def _found(self, grid: Grid, read: ReadContext, columns: Sequence[Column]) -> Table | None:
        """Return the table :meth:`find` returns, polars' engine finding every line's kind and groups in one pass.

        ``None`` where it might read a line otherwise than Python's, for :meth:`find` to read them one by one. A
        format's own :meth:`check_lines` is handed each line's match, Python's engine matching the line again by its
        kind.
        """
        kinds = [self.line, *self.kinds]
        if _overrides(self, "rows") or _polars_lines(kinds, grid.raw) is None:
            return None
        if (alternation := _alternation(tuple(kinds))) is None:
            return None
        blank = _at_once(grid.raw, pl.first().str.contains(_BLANK))
        if self.last_line is not None:
            _check_end(self.last_line, next(iter(grid.raw.filter(~blank).tail(1)), ""))
        first = self._first(grid.raw.to_list()) if self.preamble else 0
        lines, numbers, blank = grid.raw.slice(first), grid.numbers.slice(first), blank.slice(first)
        if grid.blank_rows != "keep" and blank.any():
            if grid.blank_rows == "refuse":
                raise _refused(int(numbers.filter(blank)[0]))
            lines, numbers = lines.filter(~blank), numbers.filter(~blank)
        found = _at_once(lines, pl.first().str.extract_groups(alternation)).struct  # each line's kind and its groups
        hits = (pl.when(found.field(f"k{at}").is_not_null()).then(at) for at in range(len(kinds)))
        kind = pl.select(pl.coalesce(hits)).to_series()  # the first kind each line fullmatches
        if (unread := kind.is_null().arg_true()).len():
            raise _unread(int(numbers[unread[0]]), lines[unread[0]])
        rows = kind == 0
        if not rows.any() and not read.empty:
            msg = "the report holds no rows"
            raise EmptyBodyError(msg)
        if _overrides(self, "check_lines"):  # a format's own check, handed each line's match
            numbered = zip(numbers.to_list(), kind.to_list(), lines.to_list(), strict=True)
            self.check_lines([(number, match) for number, at, line in numbered if (match := kinds[at].fullmatch(line))])
        else:  # the base rule, on the lines above the first row
            self._check_header(lines.filter(rows.cum_sum() == 0).to_list())
        cells: dict[str, pl.Series] = {}
        for column in columns:
            # The groups of each kind but a line's own are null: a field a kind's group states is the line's kind's.
            named = [
                found.field(f"k{at}_{pattern.groupindex[column.field]}")
                for at, pattern in enumerate(kinds)
                if column.field in pattern.groupindex
            ]
            if column.field in self.line.groupindex:
                values = named[0]
            else:  # stated by the latest line above it of a kind whose group names it
                values = pl.select(pl.coalesce(named).forward_fill()).to_series()
            cells[column.label] = values.filter(rows)
        frame = pl.DataFrame(cells, schema={column.label: pl.String for column in columns})
        return Table(frame, numbers.filter(rows).alias("number"))

    def rows(
        self, lines: Sequence[str], numbers: Sequence[int]
    ) -> tuple[list[tuple[dict[str, str | None], int]], list[tuple[int, re.Match[str]]]]:
        """Return each row of *lines*, its cells and the fields stated above it, with its line's number.

        And every line read, its number and its kind's match. Raises ``ReadError`` for a line of no kind. A format
        overrides it to read a line of its own (a row split over two lines). A blank line is among *lines* only where
        the format keeps it.
        """
        stated: dict[str, str | None] = {}
        records: list[tuple[dict[str, str | None], int]] = []
        read: list[tuple[int, re.Match[str]]] = []
        kinds = self.kinds
        for number, line in zip(numbers, lines, strict=True):
            if (row := self.line.fullmatch(line)) is not None:
                records.append((row.groupdict() | stated, number))
                read.append((number, row))
            else:
                framed = next((match for kind in kinds if (match := kind.fullmatch(line))), None)
                if framed is None:
                    raise _unread(number, line)
                stated |= {name: text for name, text in framed.groupdict().items() if text is not None}
                read.append((number, framed))
        return records, read

    def check_lines(self, read: Sequence[tuple[int, re.Match[str]]]) -> None:
        """Refuse a report whose lines are not its own: *read*, each line read, its number and match.

        The lines above the first row must hold a run of the header's lines, in order. A format checks more by
        overriding it (and calling it): a total line against the rows above it, each line's kind its match's ``re``.
        """
        first = next((at for at, (_, match) in enumerate(read) if match.re is self.line), len(read))
        self._check_header([match.string for _, match in read[:first]])

    def _check_header(self, above: Sequence[str]) -> None:
        """Refuse a report whose lines *above* its first row hold no run of the header's lines, in order."""
        if self.header_lines and _run_at(self.header_lines, above) is None:
            msg = f"the lines above the first row hold no column header {[kind.pattern for kind in self.header_lines]}"
            raise UnknownLayoutError(msg)

    def _first(self, lines: Sequence[str]) -> int:
        """Return the first line the table reads: past the preamble, if the report has one."""
        if not self.preamble:
            return 0
        if (first := _run_at(self.header_lines, lines)) is None:
            msg = f"the body holds no run of the header's lines {[kind.pattern for kind in self.header_lines]}"
            raise UnknownLayoutError(msg)
        return first

    def _written(self, read: ReadContext) -> list[Column]:
        """Return the columns the report writes, in the struct's order: each one a group names."""
        named = set.union(*self._groups())
        return [column for field, column in read.columns.items() if field in named]


def _blank_lines(
    lines: Sequence[str], numbers: Sequence[int], blank_rows: typing.Literal["refuse", "drop", "keep"]
) -> tuple[list[str], list[int]]:
    """Return *lines* and their *numbers*, each blank one (of whitespace alone) as the format's *blank_rows* says.

    ``"keep"`` keeps it, for the patterns to read; ``"drop"`` skips it; ``"refuse"`` raises ``ReadError``, naming it.
    """
    if blank_rows == "keep":
        return list(lines), list(numbers)
    blank = [number for number, line in zip(numbers, lines, strict=True) if not line.strip()]
    if blank and blank_rows == "refuse":
        raise _refused(blank[0])
    kept = [(line, number) for line, number in zip(lines, numbers, strict=True) if line.strip()]
    return [line for line, _ in kept], [number for _, number in kept]


@functools.lru_cache(maxsize=64)
def _alternation(kinds: tuple[re.Pattern[str], ...]) -> str | None:
    r"""Return a regex of polars' engine that fullmatches a line by the first of *kinds* that does, groups and all.

    Each kind is a group of its own, ``k0`` (a row's), ``k1`` and on, and each of its named groups ``k0_1`` and on, by
    its number in the kind's pattern: one ``extract_groups`` finds each line's kind and its groups. An alternation
    fullmatches by its first branch that does, in Python's engine as in polars' (whose match is the one a backtracking
    engine finds), each branch's groups as its own pattern's, and :func:`_translated` reads no flag, look-around or
    reference that could reach past a branch. ``None`` for a kind polars' engine may read otherwise, or an alternation
    past the size it compiles, for Python's to read the lines.
    """
    branches = []
    for at, kind in enumerate(kinds):
        if (found := _translated(kind)) is None:
            return None
        branches.append(f"(?P<k{at}>{_renamed(found[0], at, kind)})")
    regex = rf"\A(?:{'|'.join(branches)})\z"
    try:
        pl.Series([""], dtype=pl.String).str.contains(regex)
    except pl.exceptions.PolarsError:
        return None
    return regex


def _renamed(regex: str, at: int, kind: re.Pattern[str]) -> str:
    """Return *regex*, *kind* as :func:`_translated` writes it, each named group ``k{at}_{number}``: no two collide."""
    return _NAMED.sub(lambda named: f"(?P<k{at}_{kind.groupindex[named[1]]}>", regex)


#: A named group's opening in a regex :func:`_translated` writes, where a ``(`` is a group's, a literal its code point.
_NAMED: typing.Final = re.compile(r"\(\?P<([^>]+)>")


def _overrides(report: Report, method: str) -> bool:
    """Return whether *report* is of a format's own that defines its own *method* (``rows``, ``check_lines``)."""
    return getattr(type(report), method) is not getattr(Report, method)


def _check_end(last_line: re.Pattern[str], last: str) -> None:
    """Refuse a report whose last line that is not blank, *last*, is not its *last_line*: one cut short."""
    if last_line.fullmatch(last) is None:
        msg = f"the report ends with {last[:200]!r}, not {last_line.pattern!r}: it was cut"
        raise TruncatedFileError(msg)


def _refused(number: int) -> ReadError:
    """Return the error naming blank line *number*, which the report's format refuses."""
    msg = f"line {number} is blank, which the report's format refuses: its blank_rows drops or keeps one"
    return ReadError(msg, row=number)


def _unread(number: int, line: str) -> ReadError:
    """Return the error naming line *number*, *line*, which is of no kind the report reads."""
    msg = f"line {number} {line[:200]!r} is neither a row nor a line framing the table"
    return ReadError(msg, row=number)


def _run_at(kinds: Sequence[re.Pattern[str]], lines: Sequence[str]) -> int | None:
    """Return where *lines* first hold a run of lines matching *kinds*, in order, or ``None``."""
    size = len(kinds)
    return next(
        (
            at
            for at in range(len(lines) - size + 1)
            if all(kind.fullmatch(line) for kind, line in zip(kinds, lines[at : at + size], strict=True))
        ),
        None,
    )


@dataclasses.dataclass(frozen=True, kw_only=True)
class Keyed:
    """A report read long, a row per key: a row's last cells, a run per key, the keys its header line names.

    The struct's leading fields are the record's, then the key (*key*, by default the second to last field),
    then the values; a ``Numbered`` field, which no cell holds, is none of them. A framing line states the keys in a
    group named for the key field, for the rows below; a row's group named for the first value field holds every
    value, a run of one cell per value field for each key. *cell*
    finds each value cell (a run of characters other than spaces, by default) and each key, unless *key_cell* finds
    those; a row holds one run per key, or raises, naming it. Rows come record by record, a record's keys in its
    header's order. Each pattern finds what Python's ``finditer`` finds, its every match (in polars' engine where it
    reads the pattern as Python's does). A *key* that is no field the cells hold, or the last of them, raises
    ``LayoutError`` when the reader is built, as does a format that stores its cells' kinds, a sheet's (one that stores
    date cells, ``moments``): a keyed report reads text lines.
    """

    cell: re.Pattern[str] = re.compile(r"\S+")
    key_cell: re.Pattern[str] | None = None
    key: str | None = None

    def __post_init__(self) -> None:
        _check_settings(self)  # its patterns compiled from str

    def check(self, columns: Sequence[Column], stages: Stages) -> None:
        """Raise ``LayoutError`` for a key field none of *columns* is, one with no value field after it, or a sheet."""
        if getattr(stages.format, "moments", False):  # a sheet's cells, each of a kind, where a report's are text
            msg = "a keyed report reads text lines, not a sheet's cells"
            raise LayoutError(msg)
        fields = [column.field for column in columns]
        if self.key is not None and self.key not in fields:
            msg = f"the key field {self.key!r} is no field of the row read from its cells"
            raise LayoutError(msg)
        at = fields.index(self.key) if self.key is not None else len(fields) - 2
        if at < 0 or at > len(fields) - 2:
            msg = "a keyed report's row has a key field and a value field after it"
            raise LayoutError(msg)

    def shape(self, table: Table, columns: Sequence[Column], read: ReadContext) -> Table:
        """Return *table* read long, a row per key, under the struct's labels."""
        del read
        fields = [column.field for column in columns]
        at = fields.index(self.key) if self.key is not None else len(fields) - 2
        key, first, *rest = columns[at:]
        if table.kinds is not None:  # a format of one's own whose cells are of kinds, which stores no date
            msg = "a keyed report reads text lines, not a sheet's cells"
            raise LayoutError(msg)
        keyed, cells = self.cell if self.key_cell is None else self.key_cell, table.cells
        found = cells.with_columns(
            _find_all(keyed, cells.get_column(key.label)), _find_all(self.cell, cells.get_column(first.label))
        )
        # Each column by its label as written (cs.by_name): polars reads `*` and `^a$` as patterns.
        key_cells, first_cells = cs.by_name(key.label), cs.by_name(first.label)
        width = 1 + len(rest)
        wanted = found.select(key_cells.list.len().fill_null(0) * width).to_series()
        held = found.select(first_cells.list.len().fill_null(0)).to_series()
        if (wrong := (wanted != held).arg_true()).len():
            place = int(wrong[0])
            row = int(table.numbers[place])
            held_values = _count(int(held[place]), "value")
            msg = f"row {row} holds {held_values}, not {wanted[place]}: {width} for each key above it"
            raise RaggedRowError(msg, row=row)
        values = first_cells
        found = found.with_columns(
            *(values.list.gather_every(width, offset).alias(column.label) for offset, column in enumerate(rest, 1)),
            values.list.gather_every(width).alias(first.label),
        )
        split = [key.label, first.label, *(column.label for column in rest)]
        # Each row's number goes with it, the explode repeating it once per key (a row of no keys keeps one, null).
        # A column of a name no heading takes (a NUL opens it), so no label can be it.
        number = f"{_NUL}number"
        # An empty run explodes to no row and a null to one, so a row of no keys and no values holds nulls alone.
        emptied = [pl.when(cs.by_name(label).list.len() > 0).then(cs.by_name(label)) for label in split]
        long = found.with_columns(*emptied, pl.Series(number, table.numbers)).explode(cs.by_name(*split))
        return Table(long.drop(number), long[number].alias("number"))


# Each is shown, by help() and a repr, and pickled as the public module's that exports it.
_exported("flatread", Keyed, Report, Text)
