"""An export whose header is found below any title lines by its labels, each column read by its label.

:class:`FoundTable` finds the header by its key field's words and reads each column under the field its cell names;
:class:`FoundCsv` reads the export's lines from a CSV, and :class:`flatread.sheets.FoundSheet` from a workbook's first
sheet (the ``excel`` extra), so this module needs no extra.
"""

import abc
import csv
import io
import typing
from collections.abc import Collection, Sequence

import msgspec
import polars as pl

from flatread._columns import Column, _decoded
from flatread.core import TextFile, _check_switch
from flatread.errors import LayoutError, RaggedRowError, ReadError, UnknownLayoutError

__all__ = ["FoundCsv", "FoundTable"]


class FoundTable[RowT: msgspec.Struct](TextFile[RowT]):
    """An export of text lines whose header is found below any title lines, each column read by its label.

    The header is the first line with a cell that is a word of the *key* field's label (its ``Label`` and
    alternatives, each cell as :meth:`_heading` folds it). Each cell of it names a column: one word of a field's
    label, which is that field's column, a field it lacks reading as null. A cell no field's words name, two cells
    naming one field, a line wider than the header, or a value under a blank header cell (unless :attr:`_open`) raises,
    naming the line, as does a line narrower than the header (``RaggedRowError``: a body cut inside its last row). A
    line of nothing but spaces and ``-`` rules, whether a blank one or a rule, is skipped; a cell
    the format lists in *null_values* is no value, an empty one too; and a file with no rows is empty. A first column
    with no header cell whose cells are whole numbers holds the export's row numbers when the format says so
    (:attr:`_numbered_rows`).
    A line that opens a section (:attr:`_section_prefix`, then its text) states the :attr:`_section_field` field for the
    rows below. A format subclasses it with :meth:`_lines`, the file's lines of cells (:class:`FoundCsv`,
    :class:`~flatread.sheets.FoundSheet`).
    """

    _by_name = True
    _rows_required = False
    #: Whether every header cell names a column of its own, as written (an adviser roster's, read long): a blank one
    #: names none, and what is under it is not the file's; a field's words are then only what finds the header.
    _open: typing.ClassVar[bool] = False
    #: A line that opens a section (``Request Type: FOIA``), its text after this stating :attr:`_section_field` below
    #: it.
    _section_prefix: typing.ClassVar[str] = ""
    _section_field: typing.ClassVar[str] = ""
    #: Whether a first column with no header cell, its cells whole numbers, numbers the export's rows, and is no data.
    _numbered_rows: typing.ClassVar[bool] = False

    def __init__(self, row: type[RowT], *, key: str, null_values: Collection[str] = ()) -> None:
        """Lay out an export of *row*, whose header is the line naming its field *key* (refused if no field is).

        *null_values* are the cells' words for no value, besides an empty cell; a field kept as written has none.
        Raises ``LayoutError`` for a *key* that is none of *row*'s fields read from a column, or a label two share.
        """
        super().__init__(row, null_values=null_values)
        if not (keyed := [column for column in self._columns if column.field == key]):
            msg = f"the key {key!r} is no field of {row.__name__} read from a column"
            raise LayoutError(msg)
        (key_column,) = keyed
        self._key_field = key
        self._key_words = {key_column.label, *key_column.aliases}
        words = [
            (word, column.label)
            for column in self._columns
            if not (self._section_prefix and column.field == self._section_field)
            for word in (column.label, *column.aliases)
        ]
        self._words = dict(words)
        if len(self._words) != len(words):
            msg = f"two fields of {row.__name__} share a label: {sorted(word for word, _ in words)}"
            raise LayoutError(msg)

    @typing.override
    def _check_switches(self) -> None:
        super()._check_switches()
        _check_switch(self, "_numbered_rows", (False, True), {"_row_count": "_numbered_rows"})

    @typing.override
    def _label(self, name: str) -> str | None:
        return name

    def _heading(self, cell: str) -> str:
        """Return the word a header *cell* writes: the cell, unless a format folds its headers' wording."""
        return cell

    @typing.override
    def _clean(self, cells: pl.Series, column: Column) -> pl.Series:
        if column.field in self._as_written:
            return cells
        return pl.select(pl.when(~cells.str.strip_chars().is_in(self._null_values)).then(cells)).to_series()

    @abc.abstractmethod
    def _lines(self, body: bytes) -> list[list[str]]:
        """Return *body*'s lines, each its cells as text, or raise ReadError."""

    @staticmethod
    def _blank(line: Sequence[str]) -> bool:
        """Return whether *line* is blank: nothing but spaces and ``-`` rules, which no row holds."""
        return not "".join(line).strip(" -")

    @typing.override
    def _cells(self, body: bytes) -> pl.DataFrame:
        lines = self._lines(body)
        at, names = self._found_header(lines)
        header = lines[at]
        records: list[dict[str, str | None]] = []
        section: str | None = None
        for number, line in enumerate(lines[at + 1 :], start=at + 2):
            if self._blank(line):
                continue
            if self._section_prefix and line[0].startswith(self._section_prefix) and not "".join(line[1:]).strip():
                section = line[0].removeprefix(self._section_prefix).strip()
                continue
            self._check_line(number, line, header, names)
            record: dict[str, str | None] = {
                name: cell for name, cell in zip(names, line, strict=False) if name is not None
            }
            records.append(record | {self._section_field: section} if self._section_prefix else record)
        columns = [name for name in names if name is not None] if self._open else self._labels
        return pl.DataFrame(
            [[record.get(label) for label in columns] for record in records],
            schema=dict.fromkeys(columns, pl.String),
            orient="row",
        )

    def _found_header(self, lines: Sequence[Sequence[str]]) -> tuple[int, list[str | None]]:
        """Return the place among *lines* of the header, the first naming the key field, and the column each cell names.

        A blank header cell names none (``None``). Raises ``ReadError`` for no such line, a cell no field's words name,
        or two cells naming one field.
        """
        at = next((n for n, line in enumerate(lines) if self._key_words & {self._heading(c) for c in line}), None)
        if at is None:
            msg = f"the file has no header naming {self._key_field}: it is not a {self._row.__name__} file"
            raise UnknownLayoutError(msg)
        header = lines[at]
        names = [
            (cell.strip() if self._open else self._words.get(self._heading(cell))) if cell.strip() else None
            for cell in header
        ]
        if unknown := [cell for cell, name in zip(header, names, strict=True) if cell.strip() and name is None]:
            msg = f"the header names columns {self._row.__name__} does not declare: {unknown}"
            raise UnknownLayoutError(msg)
        if len(named := [name for name in names if name is not None]) != len(set(named)):
            msg = f"the header names one field twice: {header}"
            raise UnknownLayoutError(msg)
        return at, names

    def _check_line(self, number: int, line: Sequence[str], header: Sequence[str], names: Sequence[str | None]) -> None:
        """Refuse line *number*, a row's, narrower than the *header*, or holding a value under no label of *names*."""
        if len(line) < len(header):
            msg = f"line {number} has {len(line)} cells, not the header's {len(header)}: {line}"
            raise RaggedRowError(msg)
        # An unnamed first column of whole numbers holds the export's row numbers (2013's BDC file), and is no data.
        under = [cell for cell, name in zip(line, names, strict=False) if name is None]
        if self._numbered_rows and names[0] is None and line[0].strip().isdecimal():
            under = under[1:]
        if any(cell.strip() for cell in [*line[len(header) :], *([] if self._open else under)]):
            msg = f"line {number} holds a value under no label: {line}"
            raise ReadError(msg)


class FoundCsv[RowT: msgspec.Struct](FoundTable[RowT]):
    """A :class:`FoundTable` that is a CSV: UTF-8, a byte-order mark dropped, or latin-1 where it is not UTF-8."""

    @typing.override
    def _lines(self, body: bytes) -> list[list[str]]:
        try:
            return list(csv.reader(io.StringIO(_decoded(body, ("utf-8-sig", "latin-1")), newline="")))
        except csv.Error as e:  # a cell past csv's field size limit
            msg = f"the body is no delimited file: {e}"
            raise ReadError(msg) from e
