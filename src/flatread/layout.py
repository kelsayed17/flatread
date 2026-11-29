"""A clean wide table read long, a row per cell, by the reader it is composed with.

:class:`LongFile` reads a clean wide table long: a CSV, a sheet or a text table (an HTML one) whose first columns are
the record's and whose every other column is one per key (a date, a series, a maturity, a horizon), read as a row per
cell. It is composed with its reader the same way (``class _ZlbSheet(LongFile[ZlbRow], SheetFile[ZlbRow])``): each
reader asks :meth:`~flatread.core.File._layout` for the columns a body's header lays out, the struct's own unless a long
table's, and :class:`LongFile` lays out the record's columns and one per key header, each read as the value field, then
unpivots. A key may be written over several header rows (``_key_count``, a key field per row, each a group of
``_keys``), a header cell with no text may head a spacer column that holds nothing (``_spacer_columns``), the record's
columns may be found by label among the keys (``_scattered``), a heading may repeat, its column's place a key too
(``_repeats``: a CSV's ``Difference`` under each week), and a format whose table of rows with no value is an answer sets
``_rows_required`` false. A heading may be any text but a field's name: the long frame's own columns are named by
characters no heading holds. Its rows come record by record, or key by key (``_by_key``: each series' run whole). A
record field may stand among the keys (``_beside``, found by its label), or hold the record's own row where no label
tells two apart (``_numbered``, a sheet's row). It imports no reader of a format: a reader that stacks its header over
several rows says so (``File._joined_header``).
"""

import re
import typing
from collections.abc import Collection, Mapping, Sequence
from typing import Literal

import msgspec
import polars as pl

from flatread._columns import _DTYPES, _NUL, _UNIT, Column, _typed
from flatread.core import File, _check_switch, _first, _none_dtype
from flatread.errors import EmptyBodyError, LayoutError, ReadError, UnknownLayoutError

__all__ = ["LongFile"]


class LongFile[RowT: msgspec.Struct](File[RowT]):
    r"""A clean wide table read long, a row per cell, by the reader the format lists after this class.

    The row struct is the long row: its leading fields are the record's columns, each labeled as the reader's are, and
    its last two the key and the value, which name no column. Every header after the leading labels fullmatches
    :attr:`_keys`; :meth:`_key` gives the key's text from the match, typed as the key field (a whole number, a date by
    its ``Format``), or ``None`` where the key field admits it, and no two headers give one key. A header that names
    several keys (``market_value_residence_2003``) fills the :attr:`_key_count` fields before the value, each from the
    :attr:`_keys` group of its name (``(?P<measure>[a-z_]+)_(?P<year>[0-9]{4})``). Each cell under a
    key's header is a row's value, read as the reader reads the value field's cells; an empty one is a row whose value
    is ``None``, where the field admits it, or no row when :attr:`_empty_cells` is ``"drop"``. Rows come record by
    record, a record's keys in header order. An error names the table's own row and header. A format subclasses it with
    its reader (``class _ZlbSheet(LongFile[ZlbRow], SheetFile[ZlbRow])``) and names :attr:`_keys`.

    A table whose records no label tells apart (GDPNow's rows without a ticker) names :attr:`_numbered`, a leading
    field without a column that holds each record's own row, which its reader fills (a sheet's row). A record field
    whose column stands among the keys, not before them (a date or a note beside the values), is one of
    :attr:`_beside`: read from the column its label heads, wherever it stands, or ``None`` where the header has none.
    A record field another piece states (:meth:`~flatread.core.File._stated_fields`: a trailer's group, a zip member's
    name) has no column. A format that sets no :attr:`_keys` raises ``LayoutError``, when built, or, where a
    constructor of its own may set them, when read. LongFile is listed before its reader, which ends the read.
    """

    #: The regex every header after the record's labels fullmatches; a format's subclass (or its constructor) sets it.
    _keys: re.Pattern[str]
    #: What an empty value cell is: ``"keep"``, a row whose value is ``None``; ``"drop"``, no row, for a table whose
    #: blanks are cells it did not fill (a day with no trading: ``docs/examples/long_file-emptycells.csv``).
    _empty_cells: typing.ClassVar[Literal["keep", "drop"]] = "keep"
    #: How many fields before the value a header's key fills: one, from :meth:`_key`, or several, each the text of the
    #: group of :attr:`_keys` named for it (empty is ``None``, where the field admits it).
    _key_count: typing.ClassVar[int] = 1
    #: Whether a header cell with no text past the record's columns heads a spacer, a column holding nothing: not a
    #: key, and refused only if it holds a cell (``docs/examples/long_file-spacercolumns.txt``).
    _spacer_columns: typing.ClassVar[bool] = False
    #: Whether the record's columns are found by their label anywhere in the header, not leading it: a sheet whose
    #: ``Date Last Year`` sits among its regions. An empty label is the first column's.
    _scattered: typing.ClassVar[bool] = False
    #: Whether a table of a header and no rows is refused though :attr:`_rows_required` is false (a table of rows with
    #: no value is still an answer there): a format sets it for a sheet whose rows run to its end (EIA's).
    _header_needs_rows: typing.ClassVar[bool] = False
    #: Whether rows come key by key, each key's records in the table's order (a series' run whole), not record by
    #: record.
    _by_key: typing.ClassVar[bool] = False
    #: Whether the reader writes the header's key cells itself, their parts joined by U+001F (a GroupedSheet's group
    #: and label), so a cell holding one is a key's, not a stray.
    _split_keys: typing.ClassVar[bool] = False

    #: The record fields whose columns stand among the keys, each found by its label; absent, the field is ``None``.
    _beside: typing.ClassVar[Collection[str]] = ()

    @typing.override
    def _label(self, name: str) -> str | None:
        # The keys and the value name no column: a reader lays out their templates under their names.
        fields = self._row.__struct_fields__
        return name if name in {*fields[-1 - self._key_count :], self._numbered} else super()._label(name)

    @typing.override
    def _column(self, field: msgspec.structs.FieldInfo) -> Column:
        column = super()._column(field)
        # shortcut: a value column is typed by the reader's dtype alone; a dated or flagged value needs its reader's
        # per-field conversion here too, once a table has one.
        if field.name == self._row.__struct_fields__[-1] and (column.written is not None or column.flag is not None):
            msg = f"the value field {field.name!r} takes no Format or Flag"
            raise LayoutError(msg)
        return column

    @typing.override
    def _check_switches(self) -> None:
        super()._check_switches()
        self._keyed()  # a constructor that derives _keys sets it before File's (GroupedSheet's)
        _check_switch(self, "_empty_cells", ("keep", "drop"), {"_empty_rows": '_empty_cells = "drop" (or "keep")'})
        _check_switch(self, "_spacer_columns", (False, True), {"_spacers": "_spacer_columns"})
        _check_switch(self, "_header_needs_rows", (False, True), {"_bare_header_refused": "_header_needs_rows"})

    def _record(self) -> list[Column]:
        """Return the record's leading columns: the fields before the keys, but the numbered, beside, Cell and stated.

        A stated field (:meth:`~flatread.core.File._stated_fields`: a trailer's, a member's name) is no column of the
        header.
        """
        stated = self._stated_fields()
        return [
            column
            for column in self._columns[: -1 - self._key_count]
            if column.field != self._numbered
            and column.field not in self._beside
            and column.cell is None
            and column.field not in stated
        ]

    def _keyed(self) -> re.Pattern[str]:
        """Return :attr:`_keys`, or raise ``LayoutError`` for a format that sets none."""
        if not isinstance(keys := getattr(self, "_keys", None), re.Pattern):
            msg = f"the {type(self).__name__} format names no _keys, the regex every key's header matches"
            raise LayoutError(msg)
        return typing.cast("re.Pattern[str]", keys)

    def _key(self, match: re.Match[str]) -> str | None:
        """Return the text of the key a header names, from its *match*: its ``key`` group, or the whole header."""
        return str(match["key"] if "key" in match.re.groupindex else match[0])

    @typing.override
    def _layout(self, header: Sequence[str]) -> Sequence[Column]:
        self._check_marks(header)
        keys, index, value = self._keyed(), self._record(), self._columns[-1]
        places = self._record_places(header, index)
        if unnamed := [
            key.field
            for key in self._columns[-self._key_count - 1 : -1]
            if self._key_count > 1 and not self._repeats and key.field not in keys.groupindex
        ]:
            msg = f"the key fields {unnamed} are named by no group of {keys.pattern!r}, and no heading repeats"
            raise LayoutError(msg)
        beside, spacers = self._key_headings(header, places, keys)
        # A spacer is named by its place, which no key's field is (a NUL); it holds nothing. A beside field stands
        # where its label does.
        return [
            places[at]._replace(label=cell)
            if at in places
            else beside[cell.rpartition(_UNIT)[2]]._replace(label=cell)
            if cell.rpartition(_UNIT)[2] in beside
            else value._replace(field=f"{_NUL}{at}", label=cell, scalar=str)
            if cell in spacers
            else value._replace(field=cell, label=cell)
            for at, cell in enumerate(header)
        ]

    def _check_marks(self, header: Sequence[str]) -> None:
        """Refuse a *header* holding a NUL, or a U+001F where no header over several rows joins its cells by one."""
        if any(_NUL in cell for cell in header):
            msg = f"the header {list(header)!r} holds a NUL, which no heading does"
            raise UnknownLayoutError(msg)
        # A header over several rows (``above``) joins its cells by U+001F, as a reader that joins a cell's parts
        # itself does (``_split_keys``: a GroupedSheet's group and label); any other header holding one is no table's.
        joined = self._joined_header() or self._split_keys
        if not joined and any(_UNIT in cell for cell in header):
            msg = f"the header {list(header)!r} holds a U+001F, which only a header over several rows holds"
            raise UnknownLayoutError(msg)

    def _record_places(self, header: Sequence[str], index: Sequence[Column]) -> dict[int, Column]:
        """Return the record's *index* columns by their place in *header*: leading it, or found by label anywhere.

        Raises ``ReadError`` for a header that does not open with them, or (:attr:`_scattered`) holds one not once.
        """
        # A header written over more than one row ends in its label, which names the column.
        tails = [cell.rpartition(_UNIT)[2] for cell in header]
        if not self._scattered:
            if tails[: len(index)] != [column.label for column in index]:
                msg = (
                    f"the header opens {tails[: len(index)]!r}, not the record's {[column.label for column in index]!r}"
                )
                raise UnknownLayoutError(msg)
            return dict(enumerate(index))
        places = {}
        for column in index:
            # An empty label is the first column's, under an empty cell: a spacer's is empty too.
            found = [at for at, tail in enumerate(tails) if tail == column.label and (column.label or at == 0)]
            if len(found) != 1:
                msg = f"the header {list(header)!r} has no one {column.label!r} column"
                raise UnknownLayoutError(msg)
            places[found[0]] = column
        return places

    def _key_headings(
        self, header: Sequence[str], places: Mapping[int, Column], keys: re.Pattern[str]
    ) -> tuple[dict[str, Column], list[str]]:
        """Return the beside fields' columns by label, and the spacers' headings, of *header*'s cells past *places*.

        Raises ``ReadError`` for a heading that is no key, a header that names no key (where rows are required), a
        key that is a field's name, or one named twice (unless :attr:`~flatread.core.File._repeats`).
        """
        beside = {column.label: column for column in self._columns if column.field in self._beside}
        keyed = [cell for at, cell in enumerate(header) if at not in places and cell.rpartition(_UNIT)[2] not in beside]
        spacers = [cell for cell in keyed if self._spacer_columns and not cell.rpartition(_UNIT)[2]]
        if stray := [label for label in keyed if label not in spacers and not keys.fullmatch(label)]:
            msg = f"the header's columns {stray!r} are not keys, which match {keys.pattern!r}"
            raise UnknownLayoutError(msg)
        named = [label for label in keyed if label not in spacers]
        clash = {column.field for column in self._columns} & set(named)
        if (not named and self._rows_required) or clash or (not self._repeats and len(set(named)) != len(named)):
            msg = f"the header {list(header)!r} names no key, or a column twice"
            raise UnknownLayoutError(msg)
        return beside, spacers

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        pattern = self._keyed()
        wide = super()._read(body)
        if wide.is_empty() and self._header_needs_rows:  # rows with no value are an answer, a bare header is not
            msg = "the body is a header and no rows"
            raise EmptyBodyError(msg)
        keys, value = self._columns[-self._key_count - 1 : -1], self._columns[-1]
        wide, record, stray = self._record_frame(wide)
        labels = [name for name in wide.columns if name not in record and name not in stray]
        # The headings as written: a repeat's name is its heading, then a NUL.
        written = [name.partition(_NUL)[0] for name in labels]
        # Checked wide, so an error names the table's row and header, not the long frame's row.
        required = [name for name in self._required if name in wide.columns]
        kept = self._empty_cells == "keep"
        filled = kept and value.field in self._required
        among = None if kept else wide.select(pl.any_horizontal(pl.col(labels).is_not_null())).to_series()
        self._check_cells(wide, [*required, *labels] if filled else required, among)
        texts, typed = self._key_series(pattern, keys, written)
        if not labels:  # a table whose columns hold no key: no value either
            return (
                wide.select(record)
                .clear()
                .with_columns(*(key.clear() for key in typed), pl.Series(value.field, [], _DTYPES[value.scalar]))
            )
        names = self._key_frame(pattern, keys, written, texts, typed)
        # A heading can be any text but one with a NUL: the row's number and the heading's name are two of those.
        row, heading = _NUL, _NUL * 2
        unpivoted = wide.with_row_index(row).unpivot(
            labels, index=[row, *record], variable_name=heading, value_name=value.field
        )
        # unpivot lays the cells out key by key
        long = (
            (unpivoted if self._by_key else unpivoted.sort(row, maintain_order=True))
            .join(names.with_columns(pl.Series(heading, labels)), on=heading, how="left", maintain_order="left")
            .select(*record, *(key.field for key in keys), value.field)
        )
        return long if kept else long.drop_nulls(value.field)

    def _record_frame(self, wide: pl.DataFrame) -> tuple[pl.DataFrame, list[str], list[str]]:
        """Return *wide* with every record field, the record's fields in order, and the spacers' columns.

        The record's fields stand in the struct's order: its number (the reader's, first), its leading columns and
        those beside the keys, which a header may lack (a column of nulls). A field a piece states is the reader's (a
        trailer's), or is added once the long frame is read (a member's name, by ZippedFiles). Raises ``ReadError`` for
        a spacer column that holds a cell.
        """
        fields = self._columns[: -1 - self._key_count]
        stated = self._stated_fields()
        record = [column.field for column in fields if column.field in wide.columns or column.field not in stated]
        for column in fields:
            if column.field not in wide.columns and column.field not in stated:
                wide = wide.with_columns(pl.lit(None, _none_dtype(column.scalar)).alias(column.field))
        stray = [name for name in wide.columns if name.startswith(_NUL) and not name.startswith(_NUL * 2)]
        if (
            stray
            and (
                at := _first(
                    wide.select(pl.any_horizontal(pl.col(stray).is_not_null())).to_series(), self._rows_of(wide.height)
                )
            )
            is not None
        ):
            msg = f"a column with no heading holds a cell: row {at}"
            raise ReadError(msg)
        return wide, record, stray

    def _key_series(
        self, pattern: re.Pattern[str], keys: Sequence[Column], written: Sequence[str]
    ) -> tuple[list[pl.Series], list[pl.Series]]:
        """Return each key field's text from the *written* headings, and that text typed as the field.

        Raises ``ReadError`` for a key text that is not its field's type.
        """
        # Every label matches: the layout checked it.
        matches = [match for label in written if (match := pattern.fullmatch(label))]
        if len(keys) == 1:
            texts = [[self._key(match) for match in matches]]
        else:
            texts = [
                [
                    self._key_text(match[key.field], key) if key.field in pattern.groupindex else str(place)
                    for place, match in enumerate(matches, 1)
                ]
                for key in keys
            ]
        series = [pl.Series(key.field, text, pl.String) for key, text in zip(keys, texts, strict=True)]
        typed = []
        for key, text in zip(keys, series, strict=True):
            try:
                typed.append(_typed(key, text, "key"))
            except LayoutError:  # a reader declared wrong stays one: no ValueError below relabels it
                raise
            except ValueError as e:
                msg = f"the headers {list(written)!r} name keys {text.to_list()!r}, not each a {key.field}: {e}"
                raise ReadError(msg) from e
        return series, typed

    def _key_frame(
        self,
        pattern: re.Pattern[str],
        keys: Sequence[Column],
        written: Sequence[str],
        texts: Sequence[pl.Series],
        typed: Sequence[pl.Series],
    ) -> pl.DataFrame:
        """Return the *typed* keys, a column per key field, a row per heading.

        Raises ``ReadError`` for a required key that some heading names none of, or two headings naming one key.
        """
        for key, text, one in zip(keys, texts, typed, strict=True):
            if one.null_count() and key.field in self._required:
                msg = f"the headers {list(written)!r} name keys {text.to_list()!r}, not each one {key.field} once"
                raise ReadError(msg)
        names = pl.DataFrame(typed)
        if names.n_unique() != len(names):
            shown = (
                texts[0].to_list()
                if len(keys) == 1
                else [match.groupdict() for label in written if (match := pattern.fullmatch(label))]
            )
            msg = (
                f"the headers {list(written)!r} name keys {shown!r},"
                f" not each one {', '.join(key.field for key in keys)} once"
            )
            raise ReadError(msg)
        return names

    def _key_text(self, text: str | None, key: Column) -> str | None:
        """Return the text a key's group of :attr:`_keys` matched: empty is no text where the key field admits none."""
        return text if bool(text) or key.field in self._required else None
