"""The one typing engine: a table's cells typed by the row struct's fields, then checked, the same for every format.

The engine is built once per reader, from its row struct: each field's column (its label, type and markers), the
fields that must hold a value, the defaults. It holds no read's state: a read hands it the table and the read's
:class:`ReadContext`, and it returns the frame. A text cell is typed strictly: a whole number or a number trimmed,
``true`` or ``false`` or a ``Flag``'s words, a date exactly by its ``Format``; but in a format that writes each cell
exactly (a CSV's) a padded number is refused and a text cell of spaces kept. A cell its format stored as a number, a
boolean or a moment (a sheet's) is taken as that value, and a cell of another kind than its field reads is refused, so
a sheet's number never becomes text without a word.
"""

import datetime as dt
import inspect
import math
import types
import typing
from collections.abc import Collection, Mapping, Sequence

import msgspec
import polars as pl
import polars.selectors as cs

from flatread import _native
from flatread._columns import (
    _BOOLEANS,
    _DTYPES,
    _MOMENTS,
    _NUL,
    Column,
    _address,
    _bare,
    _check_markers,
    _flagged,
    _found,
    _literal,
    _marker,
    _moment,
    _parts,
    _reads_natively,
    _refused,
    _scalar_type,
    _second,
    _temporal,
    _typed,
)
from flatread._model import Cleaner, ReadContext, Table, _check_settings
from flatread.errors import LayoutError, ReadError, UnknownLayoutError
from flatread.fields import (
    Annotation,
    AsWritten,
    Carried,
    Cell,
    Flag,
    Format,
    Joined,
    Label,
    Link,
    NonFinite,
    Numbered,
    NumberText,
    Span,
    Spilled,
)

__all__ = ["Engine"]


#: The plain fields ``_native.type_plain`` types, by the name it knows each by.
_SCALARS: typing.Final[dict[object, str]] = {str: "str", int: "int", float: "float", bool: "bool"}
#: A bare date field's format: ISO 8601's, exactly.
_ISO_DATE: typing.Final = Format("%Y-%m-%d")
#: A number written as text, as a sheet of ``text_numbers`` writes one: an int's, and a float's strictly.
_WHOLE_TEXT: typing.Final = r"^-?[0-9]+$"
_DECIMAL_TEXT: typing.Final = r"^-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)$"


class Engine[RowT: msgspec.Struct]:
    """Types and checks a table as rows of *row*: built once, it serves every read and every thread.

    *null_values* are the file's words for no value; a field marked ``AsWritten()`` keeps its text exactly as the
    file writes it, whitespace included, and a cell its format stored as a number, a boolean or a moment as its
    text. A table of no rows is the reader's to refuse or take.
    *exact* is whether the format writes each cell exactly as its value (a CSV's): a
    number cell padded with whitespace (`` 5``) is refused, not trimmed, and a text cell of spaces is that text, not
    no value; a :class:`~flatread.Padded` cleaner strips them first. In every format a float cell whose digits
    are not all zero but which reads as ``0.0`` (``1e-400``, an underflow) is refused.
    """

    def __init__(
        self,
        row: type[RowT],
        *,
        null_values: Collection[str] = (),
        exact: bool = False,
        moments: bool = False,
        text_numbers: bool = False,
    ) -> None:
        if keyword := [p.name for p in inspect.signature(row).parameters.values() if p.kind is p.KEYWORD_ONLY]:
            msg = f"the fields {keyword} of {row.__name__} are keyword-only, and a reader builds its rows by position"
            raise LayoutError(msg)
        self.row = row
        fields = msgspec.structs.fields(row)
        own = [_column(field, moments=moments) for field in fields]
        #: The fields marked ``Numbered()``, which no cell holds: each row's number, as its marker counts it.
        self.numbered: dict[str, Numbered] = {
            field.name: marker for field in fields if (marker := _marker(_metadata(field.type), Numbered)) is not None
        }
        # A label two fields share is two columns, by place (a header writes ``%`` twice): the later ones are named
        # as a finder names a repeated heading's later columns, by the label, a NUL and their count. A numbered field
        # is no column, so it shares no label.
        seen: dict[str, int] = {}
        #: Each field's column; a ``Joined`` field's is two, its own and its second's, each read as text.
        self.columns = []
        for column in (part for field in own for part in _parts(field)):
            if column.field in self.numbered:
                self.columns.append(column)
                continue
            seen[column.label] = count = seen.get(column.label, -1) + 1
            self.columns.append(column._replace(label=f"{column.label}{_NUL}{count}") if count else column)
        #: The columns a file's cells hold: every field's but a numbered one's, which the engine fills itself.
        self.held = [column for column in self.columns if column.field not in self.numbered]
        laid = {column.field: column.label for column in self.columns}
        # Each field's own column, under its label as laid out; a Joined one's two cells are joined into its value.
        self._own = [column._replace(label=laid[column.field]) for column in own]
        self._joined = [column for column in self._own if column.joined is not None]
        #: The columns read as their cells' text, whatever a sheet stored: each ``Joined`` field's two.
        self.texts = frozenset(name for column in self._joined for name in (column.field, _second(column.field)))
        self.fields = [field.name for field in fields]
        self.labels = [column.label for column in self.columns]
        self._null_values = list(null_values)
        #: The fields marked ``AsWritten()``: each cell its text, exactly as the file writes it.
        self.as_written = frozenset(
            field.name for field in fields if any(isinstance(meta, AsWritten) for meta in _metadata(field.type))
        )
        #: The float fields marked ``NonFinite()``: NaN and the infinities are values there, refused everywhere else.
        self.non_finite = frozenset(
            field.name for field in fields if any(isinstance(meta, NonFinite) for meta in _metadata(field.type))
        )
        _check_words(fields, null_values)
        #: The ``NonFinite`` fields that name the file's words for them: each NaN or infinity is written so, or refused.
        self.non_finite_words = {
            field.name: marker
            for field in fields
            if (marker := _marker(_metadata(field.type), NonFinite)) is not None and marker != NonFinite()
        }
        #: The number fields marked ``NumberText()``: a sheet's text cell there is its text's number.
        self.number_text = frozenset(
            field.name for field in fields if any(isinstance(meta, NumberText) for meta in _metadata(field.type))
        )
        #: The fields marked ``Link()``: each cell's link's ``href``, which only a page's format reads.
        self.links = frozenset(
            field.name for field in fields if any(isinstance(meta, Link) for meta in _metadata(field.type))
        )
        #: The fields marked ``Carried()``: an empty cell is the one above it, once cleaned, before it is typed.
        self.carried = frozenset(
            field.name for field in fields if any(isinstance(meta, Carried) for meta in _metadata(field.type))
        )
        spilled = [field.name for field in fields if _marker(_metadata(field.type), Spilled) is not None]
        if len(spilled) > 1:
            msg = f"the fields {spilled} are Spilled, and a wide row's surplus cells spill into one field"
            raise LayoutError(msg)
        #: The field marked ``Spilled()``, if one is: a line wider than its header holds its surplus cells there.
        self.spilled = spilled[0] if spilled else None
        self._exact = exact
        self._text_numbers = text_numbers
        self._defaults = {
            field.name: field.default
            for field in fields
            if field.default is not msgspec.NODEFAULT and field.default is not None
        }
        self._required = [
            field.name
            for field in fields
            if types.NoneType not in typing.get_args(_bare(field.type)) and field.name not in self._defaults
        ]
        #: The fields that hold a value on every row: none admits ``None`` or has a default (a ``Joined`` one's two).
        seconds = {_second(column.field) for column in self._joined if column.field in self._required}
        self.required = frozenset(self._required) | seconds
        self._metas = {field.name: _metas(field.type) for field in fields}
        _check_metas(own, self._metas)
        self.dtypes = {
            column.field: _DTYPES.get(column.scalar) or _temporal(column.scalar, column.written) for column in self._own
        }

    def frame(
        self, table: Table, read: ReadContext, cleaners: Sequence[Cleaner] = (), found: pl.Series | None = None
    ) -> pl.DataFrame:
        """Return *table* typed as the row's fields, with what *read* states on every row, checked; or raise.

        *found* is the numbers of the table's rows as its finder found them, before a shape: a ``Numbered(of="table")``
        field is each row's place there (the table's own rows, where none is given).
        """
        if stated := sorted(self.numbered.keys() & read.stated.keys()):  # a finder's group, a part's name
            msg = f"the fields {stated} are Numbered, so no stage states them: they are each row's number"
            raise LayoutError(msg)
        expected = [column.label for column in self.held if column.field not in read.stated]
        if table.cells.columns != expected:
            msg = f"the header {[_shown(c) for c in table.cells.columns]} is not {[_shown(c) for c in expected]}"
            raise UnknownLayoutError(msg)
        numbers = table.numbers
        # A column a format read typed (a CSV's numbers, by polars' parser) is its values.
        fused = {
            column.field: table.cells[column.label].alias(column.field)
            for column in self.held
            if column.label in table.cells.columns and table.cells.schema[column.label] != pl.String
        }
        if table.kinds is None and not cleaners:
            fused |= self._fused(table, fused)
        typed = []
        for column in self.columns:
            if (marker := self.numbered.get(column.field)) is not None:  # no cell's, whatever its label
                typed.append(_numbered(marker, numbers, numbers if found is None else found).alias(column.field))
            elif column.field in fused:
                typed.append(fused[column.field])
            elif column.label in table.cells.columns:
                typed.append(self._typed(column, table, cleaners, numbers))
            else:  # a field the file states once, for every row (a trailer's stamp, a sheet's Cell)
                where = read.stated_at.get(column.field, "the stated values")  # its row, or what states it
                if (cell := read.cells.get(column.field)) is not None:  # typed by its kind, as its column's cell
                    value = self._held(column, self._typed(column, cell, cleaners, cell.numbers), where)
                else:
                    value = self.stated(column, read.stated[column.field], cleaners, where)
                typed.append(value.new_from_index(0, table.cells.height))
        frame = self._join(pl.DataFrame(typed), numbers)
        return self._checked(frame, numbers)

    def rows(self, frame: pl.DataFrame) -> list[RowT]:
        """Return *frame*'s rows as structs, by position: :meth:`frame` typed and checked every column."""
        return list(map(self.row, *(column.to_list() for column in frame.iter_columns()), strict=True))

    # --- typing ---

    def _join(self, frame: pl.DataFrame, numbers: pl.Series) -> pl.DataFrame:
        """Return *frame* with each ``Joined`` field's two text cells joined and read as one by its Format.

        Raises ``ReadError`` for a row holding one of the two cells and not the other.
        """
        for column in self._joined:
            assert column.joined is not None  # noqa: S101 (a Joined field's)
            assert column.written is not None  # noqa: S101 (_check_markers refuses a Joined field of no Format)
            first, second = frame[column.field], frame[_second(column.field)]
            if (found := _found(first.is_null() != second.is_null(), numbers)) is not None:
                label, row = _shown(column.label), found[1]
                msg = (
                    f"row {row} holds one of the {label!r} and {column.joined.label!r} cells, which write one value"
                    " together: both hold it, or neither"
                )
                raise ReadError(msg, row=row, label=label)
            text = pl.select(pl.concat_str(first, second, separator=column.joined.separator)).to_series()
            value = _moment(
                text.alias(_shown(column.label)), _temporal(column.scalar, column.written), column.written, numbers
            )
            frame = frame.with_columns(value.alias(column.field)).drop(second.name)
        return frame

    def _fused(self, table: Table, done: Collection[str] = ()) -> dict[str, pl.Series]:
        """Return the text table's plain columns (text, numbers, booleans) typed natively, by field.

        ``_native.type_plain`` types each in one pass by the rules :meth:`_typed` reads a column by
        (``rust/typing.rs``); a column a cell of which is not its type is left out, for :meth:`_typed` to raise on,
        naming the cell. A column of *done*'s fields a format has typed already; a carried one is filled first.
        """
        plain = [
            column
            for column in self.held
            if column.label in table.cells.columns
            and column.written is None
            and column.flag is None
            and column.scalar in _SCALARS
            and column.field not in done
            and column.field not in self.carried
        ]
        if not plain:
            return {}
        # By place: Arrow's C schema names a column by a C string, which a repeated heading's NUL would end.
        stream, refused = _native.type_plain(
            table.cells.select(cs.by_name(column.label).alias(str(at)) for at, column in enumerate(plain)),
            [(column.field, _SCALARS[column.scalar], column.field in self.as_written) for column in plain],
            self._null_values,
            self._exact,
        )
        typed = pl.DataFrame(stream).rechunk()  # typed a piece at a time: each column one chunk again, as read
        # A NaN or an infinity a NonFinite field's words do not write is refused too, for _typed to name.
        misworded = {
            column.field
            for column in plain
            if column.field in self.non_finite_words
            and column.field not in refused
            and (
                _misworded(table.cells[column.label], typed[column.field], self.non_finite_words[column.field]).any()
                or _spaced(table.cells[column.label]).any()
            )
        }
        return {column.field: typed[column.field] for column in plain if column.field not in {*refused, *misworded}}

    def _blanked(self, column: Column, text: pl.Series, cleaners: Sequence[Cleaner]) -> pl.Series:
        """Return *column*'s text cells, a blank one no value, cleaned, and one of the null words no value.

        A cleaner is handed the column and its cells under its label as written (a repeated label's own, ``%``).
        """
        if column.field in self.as_written:
            return text
        if not (self._exact and column.scalar is str):  # a CSV's text cell of spaces is that text
            text = text.to_frame().select(pl.when(pl.first().str.strip_chars() != "").then(pl.first())).to_series()
        shown = column._replace(label=_shown(column.label))
        text = text.alias(shown.label)
        for cleaner in cleaners:
            text = cleaner.clean(text, shown)
        return text.replace(list(dict.fromkeys(["", *self._null_values])), None)  # polars' replace takes no word twice

    def _from_cells(
        self, column: Column, cells: pl.Series, cleaners: Sequence[Cleaner], numbers: pl.Series
    ) -> pl.Series:
        """Return *column*'s values from a text table's *cells*, blanked, cleaned, carried down and typed.

        A column of few distinct cells (a long table's record, its date repeated on each key's row) is typed a cell
        once, unless a cleaner cleans it, which may read the column whole, it is carried, each cell by the one above,
        or the native core types it, faster cell by cell than a join finds a cell's value (a date in a format it reads).
        """
        if column.field in self.non_finite_words:  # a file that names its words writes each number exactly
            shown = column._replace(label=_shown(column.label))
            cleaned = cells.alias(shown.label)
            for cleaner in cleaners:  # a Padded() file pads its cells, so one of spaces alone is empty
                cleaned = cleaner.clean(cleaned, shown)
            _refuse(_spaced(cleaned), cells, column, "number", numbers)
        if column.field in self.carried:
            return self._from_text(column, self._blanked(column, cells, cleaners).forward_fill(), numbers)
        if (
            not cleaners
            and column.written is not None
            and _reads_natively(column.written, dtype := _temporal(column.scalar, column.written))
        ):
            # Blanked and typed in one pass of the native core, as _blanked and _from_text read a date field's cells.
            nulls = None if column.field in self.as_written else self._null_values
            shown = cells.alias(_shown(column.label))
            return _moment(shown, dtype, column.written, numbers, nulls=nulls).alias(column.field)
        if cleaners:
            return self._from_text(column, self._blanked(column, cells, cleaners), numbers)
        uniques = cells.unique(maintain_order=True)
        if uniques.len() * 2 > cells.len():
            return self._from_text(column, self._blanked(column, cells, cleaners), numbers)
        try:
            values = self._from_text(column, self._blanked(column, uniques, cleaners), 1)
        except ReadError:  # typed whole again, to name the first row holding the cell refused
            return self._from_text(column, self._blanked(column, cells, cleaners), numbers)
        typed = pl.DataFrame({"cell": uniques, "value": values})
        joined = (
            cells.alias("cell").to_frame().join(typed, on="cell", how="left", nulls_equal=True, maintain_order="left")
        )
        return joined["value"].alias(values.name)

    def _from_text(self, column: Column, text: pl.Series, numbers: int | pl.Series | str) -> pl.Series:
        """Return *column*'s values from its text cells: the rules every text format shares.

        In an exact format a number cell padded with whitespace is refused; in any, a float that underflows to 0.0.
        *numbers* numbers the rows, or says what states a value no row does (:func:`~flatread._columns._refused`).
        """
        if column.written is None and column.scalar in _MOMENTS - {dt.date}:  # a sheet's moment field, as text here
            _refuse(text.is_not_null(), text, column, "date cell: its field names no Format for text", numbers)
            return pl.repeat(None, text.len(), dtype=_temporal(column.scalar, None), eager=True).alias(column.field)
        number = column.written is None and column.flag is None and column.scalar in (int, float)
        what = "whole number" if column.scalar is int else "number"
        if number and self._exact:
            _refuse(text.is_not_null() & (text != text.str.strip_chars()), text, column, what, numbers)
        values = _typed(column._replace(label=_shown(column.label)), text, numbers)
        if number and column.scalar is float and pl.select(_any_underflowed(pl.lit(text), pl.lit(values))).item():
            under = (values == 0) & text.str.contains(_DIGIT)
            _refuse(under, text, column, "number a float holds: it underflows to 0.0", numbers)
        if (words := self.non_finite_words.get(column.field)) is not None:
            _refuse(_misworded(text, values, words), text, column, what, numbers)
        return values

    def _typed(self, column: Column, table: Table, cleaners: Sequence[Cleaner], numbers: pl.Series) -> pl.Series:
        if table.kinds is None or column.label in table.written:
            return self._from_cells(column, table.cells[column.label], cleaners, numbers)
        text = self._blanked(column, table.cells[column.label], cleaners)
        assert table.floats is not None  # noqa: S101 (a Cells grid has all three)
        assert table.moments is not None  # noqa: S101
        kinds = table.kinds[column.label]
        floats, moments = table.floats[column.label], table.moments[column.label]
        if column.field in self.carried:  # an empty cell is the one above it, its kind and value too
            above = _above(text)
            text, kinds, floats, moments = (series.gather(above) for series in (text, kinds, floats, moments))
        is_text = kinds.is_null() | (kinds == "text")
        if column.scalar is str:
            if column.field in self.as_written or column.field in self.texts:
                return text.alias(column.field)
            _refuse(text.is_not_null() & ~is_text, text, column, "text cell: mark the field AsWritten()", numbers)
            return text.alias(column.field)
        if column.scalar in (int, float):
            return self._number(column, text, kinds, floats, numbers)
        if column.scalar is bool:
            stored = (kinds == "bool").fill_null(value=False)
            _refuse(text.is_not_null() & ~stored & ~is_text, text, column, "boolean or text cell", numbers)
            spelled = text.zip_with(~stored, _nulls(text)).alias(_shown(column.label))
            values = (
                _flagged(spelled, column.flag, numbers)
                if column.flag is not None
                else _booleans(spelled, column, numbers)
            )
            native = text.replace_strict(_BOOLEANS, default=None, return_dtype=pl.Boolean)
            return native.zip_with(stored, values).alias(column.field)
        # A date or time: a moment cell is its value; a text cell is read by its field's format.
        stored = text.is_not_null() & (kinds == "moment").fill_null(value=False)
        if column.written not in (None, _ISO_DATE):  # a number cell's digits, text in its own Format (%Y%m: 198803)
            is_text = is_text | (kinds == "number").fill_null(value=False)
        if column.written is None and column.scalar is not dt.date:  # no Format: a moment cell alone
            _refuse(
                text.is_not_null() & ~stored, text, column, "date cell: its field names no Format for text", numbers
            )
        _refuse(text.is_not_null() & ~stored & ~is_text, text, column, "date cell or text", numbers)
        written = column.written or _ISO_DATE
        dtype = _temporal(column.scalar, written)
        spelled = text.zip_with(~stored, _nulls(text))
        parsed = _moment(spelled.alias(_shown(column.label)), dtype, written, numbers)
        native = (
            moments.dt.date()
            if column.scalar is dt.date
            else moments.dt.time()
            if column.scalar is dt.time
            else moments
        )
        return parsed.zip_with(~stored, native.cast(dtype)).alias(column.field)

    def _number(
        self, column: Column, text: pl.Series, kinds: pl.Series, floats: pl.Series, numbers: pl.Series
    ) -> pl.Series:
        """Return a number field's values from a sheet's cells: its number cells, and its text ones if it writes them.

        A number cell that is one of the file's words for none (a stored NaN, written ``NaN``) holds none. Where the
        format reads numbers written as text (``Sheet(text_numbers=True)``), or the field is marked ``NumberText()``, a
        text cell is its text's number, strictly:
        an int's is digits after an optional ``-``, of 64 bits, read digit for digit; a float's a decimal (``-1.03``,
        ``.5``; no exponent, ``nan`` or ``inf``).
        """
        stored = (kinds == "number").fill_null(value=False)
        texts = self._text_numbers or column.field in self.number_text
        written = text.is_not_null() & ~stored & (kinds.is_null() | (kinds == "text")) if texts else None
        other = text.is_not_null() & ~stored if written is None else text.is_not_null() & ~stored & ~written
        _refuse(other, text, column, "number cell", numbers)
        floats = pl.select(pl.when(text.is_not_null() & stored).then(floats)).to_series().alias(floats.name)
        whole = column.scalar is int
        if written is not None:
            pattern = _WHOLE_TEXT if whole else _DECIMAL_TEXT
            _refuse(written & ~text.str.contains(pattern), text, column, "whole number" if whole else "number", numbers)
        if not whole:
            if written is None:
                return floats.alias(column.field)
            return floats.fill_null(text.cast(pl.Float64, strict=False)).alias(column.field)
        _refuse(floats != floats.floor(), text, column, "whole number", numbers)
        _refuse(~floats.is_between(*_INT_RANGE, closed="left"), text, column, "whole number of 64 bits", numbers)
        _refuse(
            floats.abs() >= _EXACT_INT, text, column, "whole number a number cell holds exactly (below 2**53)", numbers
        )
        values = floats.cast(pl.Int64, strict=True)
        if written is None:
            return values.alias(column.field)
        digits = pl.select(pl.when(written).then(text.cast(pl.Int64, strict=False))).to_series()
        _refuse(written & digits.is_null(), text, column, "whole number of 64 bits", numbers)
        return values.fill_null(digits).alias(column.field)

    # --- checks ---

    def _checked(self, frame: pl.DataFrame, numbers: pl.Series) -> pl.DataFrame:
        if wrong := {name: str(dtype) for name, dtype in frame.schema.items() if dtype != self.dtypes[name]}:
            msg = f"the engine typed {wrong}, not {self.row.__name__}'s {[str(self.dtypes[n]) for n in wrong]}"
            raise LayoutError(msg)
        if self._defaults:
            frame = frame.with_columns(pl.col(name).fill_null(value) for name, value in self._defaults.items())
        labels = {column.field: _shown(column.label) for column in self._own}
        for column in self._own:
            self._refuse_nan(column, frame[column.field], numbers)
        empty = {labels[name]: found[1] for name in self._required if (found := _found(frame[name].is_null(), numbers))}
        if empty:
            row = min(empty.values())
            msg = (
                f"the {list(empty)} columns have an empty cell, a short row or no column, and every cell holds a value:"
                f" row {row}"
            )
            raise ReadError(msg, row=row, label=next(label for label, at in empty.items() if at == row))
        for column in self._own:
            self._refuse_bounds(column, frame[column.field], numbers)
        return frame

    def stated(self, column: Column, text: str | None, cleaners: Sequence[Cleaner], at: int | str) -> pl.Series:
        """Return *column*'s one value, the *text* a stage states for every row, typed and checked as a cell is.

        Its errors name *at*, where it was stated (:meth:`_held`): a reader types a ``Given``'s values so when it is
        built, as each read would.
        """
        value = self._from_text(column, self._blanked(column, pl.Series(column.label, [text], pl.String), cleaners), at)
        return self._held(column, value, at)

    def _held(self, column: Column, value: pl.Series, at: int | str) -> pl.Series:
        """Return *column*'s *value*, which a stage states for every row, checked as a row's is, its errors naming *at*.

        *at* is where the value was stated (``ReadContext.stated_at``): the row of the file stating it, or what states
        it where no row does. A field every row holds holds a value, its ``Literal`` and its bounds are kept, and a
        float that is NaN or an infinity is no number, but a ``NonFinite`` one's; no value of a field with a default
        is its default, which :meth:`_checked` fills in.
        """
        label = _shown(column.label)
        if column.field in self._required and value.is_null().any():
            if isinstance(at, str):
                msg = f"the {label!r} value of {at} is empty, and every row holds one"
                raise ReadError(msg, label=label)
            msg = (
                f"the [{label!r}] columns have an empty cell, a short row or no column, and every cell holds a value:"
                f" row {at}"
            )
            raise ReadError(msg, row=at, label=label)
        self._refuse_nan(column, value, at)
        self._refuse_bounds(column, value, at)
        return value

    def _refuse_nan(self, column: Column, values: pl.Series, at: int | pl.Series | str) -> None:
        """Raise ``ReadError`` for NaN or an infinity among a float *column*'s *values*, but a ``NonFinite`` one's.

        *at* numbers the rows, or says what states a value no row does, as :func:`~flatread._columns._refused` takes it.
        """
        if values.dtype != pl.Float64 or column.field in self.non_finite:
            return
        if (found := _found(~values.is_finite().fill_null(value=True), 1 if isinstance(at, str) else at)) is None:
            return
        place, row = found
        label = _shown(column.label)
        if isinstance(at, str):
            msg = f"the {label!r} value {values[place]!r} of {at} is NaN or an infinity, which is no number here"
            raise ReadError(msg, label=label)
        msg = f"the [{label!r}] column holds NaN or an infinity, which is no number here: row {row}"
        raise ReadError(msg, row=row, label=label)

    def _refuse_bounds(self, column: Column, values: pl.Series, at: int | pl.Series | str) -> None:
        """Raise ``ReadError`` for one of *column*'s *values* outside its ``Literal`` or a msgspec ``Meta`` bound."""
        if column.literal is not None:
            what = f"one of its values {list(column.literal)!r}"
            _refuse_values(values, ~values.is_in(column.literal), column, what, at)
        for meta in self._metas[column.field]:
            for bound, (passes, words) in _BOUNDS.items():
                if (limit := getattr(meta, bound)) is not None:
                    _refuse_values(values, ~passes(values, limit), column, f"{words} {limit!r}", at)


def _shown(label: str) -> str:
    """Return the label a column is shown by: a repeated label's later column's name, without its NUL and count."""
    return label.partition(_NUL)[0]


def _column(field: msgspec.structs.FieldInfo, *, moments: bool = False) -> Column:
    """Return *field*'s column: its label (its own name, where it names no ``Label``), type and markers.

    A date-and-time or time field names the ``Format`` its text is written in, unless the format stores *moments*
    (a sheet's date cells): then a field of none reads a moment cell alone, and refuses a text one. A ``Joined`` field
    is a date or time that names its ``Format``, and no ``Span``; another raises ``LayoutError``, as does a ``Cell``
    whose address is no cell as Excel names one, a ``NonFinite`` field that is no float or a word of it that polars
    reads as no value of its, a ``NumberText`` one that is no number, a carried ``Cell``, a ``Numbered`` field that is
    no int or takes another marker, or a ``Spilled`` one that is no text or a ``Cell``'s.
    """
    metadata = _metadata(field.type)
    for marker in metadata:  # a marker's settings, before any reads one
        _check_settings(marker, f"the field {field.name!r}'s")
    cell = _marker(metadata, Cell)
    joined = _marker(metadata, Joined)
    named = _marker(metadata, Label)
    annotated = _marker(metadata, Annotation)
    try:
        scalar = _scalar_type(field.type)
    except LayoutError as e:
        msg = f"the field {field.name!r}: {e}"
        raise LayoutError(msg) from e
    if _marker(metadata, Numbered) is not None:
        _check_numbered(field, scalar, metadata)
    if cell is not None and _marker(metadata, Carried) is not None:
        msg = f"the field {field.name!r} is a Cell's, one cell for every row, so it carries nothing down"
        raise LayoutError(msg)
    if (non_finite := _marker(metadata, NonFinite)) is not None:
        _check_non_finite(field.name, scalar, non_finite)
    if _marker(metadata, NumberText) is not None and scalar not in (int, float):
        msg = f"the field {field.name!r} is no int or float, so it takes no NumberText"
        raise LayoutError(msg)
    if _marker(metadata, Spilled) is not None and (scalar is not str or cell is not None):
        msg = (
            f"the field {field.name!r} is no text, so it takes no Spilled"
            if cell is None
            else f"the field {field.name!r} is a Cell's, one cell for every row, so no row spills into it"
        )
        raise LayoutError(msg)
    written = _marker(metadata, Format)
    if written is None and scalar is dt.date and joined is None:
        written = _ISO_DATE  # a bare date is ISO 8601's, exactly
    if written is None and scalar in _MOMENTS - {dt.date} and not moments and joined is None:
        msg = f"the field {field.name!r} needs the Format its text is written in"
        raise LayoutError(msg)
    column = Column(
        field.name,
        field.name if named is None else named.text,
        scalar,
        written,
        _marker(metadata, Flag),
        _marker(metadata, Span),
        aliases=() if named is None else tuple(named.alternatives),
        joined=joined,
        cell=None if cell is None else _address(cell.address),
        literal=_literal(field.type),
        annotation=None if annotated is None else annotated.type,
    )
    _check_markers(column)
    return column


#: The markers a field's cells are read by, of which a numbered field, holding no cell, takes none.
_CELL_MARKERS: typing.Final = (
    Annotation,
    AsWritten,
    Carried,
    Cell,
    Flag,
    Format,
    Joined,
    Label,
    Link,
    NonFinite,
    NumberText,
    Span,
    Spilled,
)


#: Each of a ``NonFinite``'s words: its keyword, the value it writes, and how an error names that value.
_NON_FINITE_WORDS: typing.Final = (
    ("nan", math.nan, "NaN"),
    ("inf", math.inf, "positive infinity"),
    ("minus_inf", -math.inf, "negative infinity"),
)


def _check_non_finite(name: str, scalar: object, marker: NonFinite) -> None:
    """Raise ``LayoutError`` for a ``NonFinite`` field that is no float, or a word polars reads as no value of its."""
    if scalar is not float:
        msg = f"the field {name!r} is no float, so it takes no NonFinite"
        raise LayoutError(msg)
    for keyword, value, what in _NON_FINITE_WORDS:
        if (word := getattr(marker, keyword)) is None:
            continue
        read = pl.Series([word], dtype=pl.String).cast(pl.Float64, strict=False)[0] if isinstance(word, str) else None
        if read is None or str(read) != str(value):  # str, as nan is no nan's equal: 'nan', 'inf', '-inf'
            shown = "no number" if read is None else read
            msg = f"the field {name!r}'s NonFinite writes {what} as {word!r}, which polars reads as {shown}"
            raise LayoutError(msg)


def _check_metas(columns: Sequence[Column], metas: Mapping[str, Sequence[msgspec.Meta]]) -> None:
    """Raise ``LayoutError`` for a msgspec ``Meta`` a field cannot be held to.

    A key no read checks (``tz``), which msgspec's own validation holds the field to: a read checks the bounds of
    :data:`_BOUNDS` alone, and leaves the keys that document a field (its JSON schema's ``title``, ``description``,
    ``examples``, ``extra_json_schema`` and ``extra``). A text's bound (a pattern, a length) on a field that is no text,
    or a pattern polars' regex engine cannot compile: it checks the pattern on every read, in polars' (Rust) regex
    dialect, not Python's, which has no look-around and whose ``$`` matches at the text's end alone.
    """
    for name, held in metas.items():
        for meta in held:
            if unchecked := [key for key, _ in meta.__rich_repr__() if key not in _BOUNDS and key not in _DOCUMENTS]:
                msg = (
                    f"the field {name!r}'s Meta sets {unchecked[0]}, which no read checks: a read checks ge, gt, le,"
                    " lt, multiple_of, min_length, max_length and pattern, matched in polars' (Rust) regex dialect"
                )
                raise LayoutError(msg)
    scalars = {column.field: column.scalar for column in columns}
    for name, held in metas.items():
        if scalars[name] is not str and (
            bound := next((b for b in _TEXT_BOUNDS for m in held if getattr(m, b) is not None), None)
        ):
            msg = f"the field {name!r} is no text, so its Meta takes no {bound}: msgspec reads it of a text alone"
            raise LayoutError(msg)
        for pattern in (meta.pattern for meta in held if meta.pattern is not None):
            try:
                pl.Series([""]).str.contains(pattern)
            except pl.exceptions.PolarsError as e:
                reason = str(e).partition("\nThis error occurred")[0]
                msg = f"the field {name!r}'s pattern {pattern!r} is no regex polars compiles: {reason}"
                raise LayoutError(msg) from e


def _check_words(fields: Sequence[msgspec.structs.FieldInfo], null_values: Collection[str]) -> None:
    """Raise ``LayoutError`` for a field whose ``Flag`` or ``NonFinite`` writes a value as a word for no value."""
    nulls = set(null_values)
    for field in fields:
        metadata = _metadata(field.type)
        words = list(_marker(metadata, Flag) or ())
        if (non_finite := _marker(metadata, NonFinite)) is not None:
            words += [word for word in (non_finite.nan, non_finite.inf, non_finite.minus_inf) if word is not None]
        if clash := sorted(nulls.intersection(words)):
            msg = f"the field {field.name!r} writes {clash} as its values, which the reader reads as no value"
            raise LayoutError(msg)


def _spaced(text: pl.Series) -> pl.Series:
    """Return where *text* is a cell of spaces alone: no value to a plain field, no number to an exact one."""
    return pl.select(text.is_not_null() & (text != "") & (text.str.strip_chars() == "")).to_series()


def _misworded(text: pl.Series, values: pl.Series, words: NonFinite) -> pl.Series:
    """Return where *values*, read from *text*, holds NaN or an infinity not written in *words*' word for it.

    A value *words* names no word for is never written. *text* is compared as a number is read from it, trimmed.
    """
    word = (
        pl.when(values.is_nan())  # first: polars orders NaN above every number
        .then(pl.lit(words.nan, pl.String))
        .when(values > 0)
        .then(pl.lit(words.inf, pl.String))
        .otherwise(pl.lit(words.minus_inf, pl.String))
    )
    return pl.select(~values.is_finite() & (text.str.strip_chars() != word).fill_null(value=True)).to_series()


def _check_numbered(field: msgspec.structs.FieldInfo, scalar: object, metadata: tuple[object, ...]) -> None:
    """Raise ``LayoutError`` for a ``Numbered`` field that is no int, takes a cell's marker, or is counted wrong."""
    markers = [meta for meta in metadata if isinstance(meta, Numbered)]
    if len(markers) > 1:
        msg = f"the field {field.name!r} is Numbered {len(markers)} times, and a row has one number"
        raise LayoutError(msg)
    numbered = markers[0]
    if numbered.of == "file" and numbered.start != 1:
        msg = (
            f"the field {field.name!r} is numbered by the file, which numbers its rows itself, from no {numbered.start}"
        )
        raise LayoutError(msg)
    if scalar is not int or types.NoneType in typing.get_args(_bare(field.type)):
        msg = f"the field {field.name!r} is Numbered, so it is an int, each row's number, not {_bare(field.type)!r}"
        raise LayoutError(msg)
    if others := [type(meta).__name__ for meta in metadata if isinstance(meta, _CELL_MARKERS)]:
        msg = f"the field {field.name!r} is Numbered, so no cell holds it and it takes no {others[0]}"
        raise LayoutError(msg)


def _numbered(marker: Numbered, numbers: pl.Series, found: pl.Series) -> pl.Series:
    """Return each row's number as *marker* counts it: the file's, or its row's place among the *found* table's rows.

    *numbers* are the rows' numbers in the file, and *found* the numbers of the rows the finder found, in its order,
    before a shape: a long table's rows from one row of the file take that row's place.
    """
    if marker.of == "file":
        return numbers.cast(pl.Int64)
    places = pl.int_range(marker.start, marker.start + found.len(), dtype=pl.Int64, eager=True)
    first = pl.DataFrame({"number": found, "place": places}).unique("number", keep="first", maintain_order=True)
    return numbers.replace_strict(first["number"], first["place"], return_dtype=pl.Int64)


def _metadata(annotation: object) -> tuple[object, ...]:
    return typing.get_args(annotation)[1:] if typing.get_origin(annotation) is typing.Annotated else ()


def _above(text: pl.Series) -> pl.Series:
    """Return each row's own place where *text* holds a value, else the place of the nearest row above that does."""
    place = pl.int_range(pl.len(), dtype=pl.UInt32)
    return text.to_frame().select(pl.when(pl.first().is_not_null()).then(place).forward_fill()).to_series()


def _nulls(text: pl.Series) -> pl.Series:
    return pl.repeat(None, text.len(), dtype=pl.String, eager=True)


def _booleans(text: pl.Series, column: Column, numbers: int | pl.Series) -> pl.Series:
    values = text.replace_strict(_BOOLEANS, default=None, return_dtype=pl.Boolean)
    _refuse(text.is_not_null() & values.is_null(), text, column, "true or false", numbers)
    return values


#: The whole numbers an ``int`` field holds, 64 bits' (a float load reads ``1e20`` as one), as floats: low, high.
_INT_RANGE: typing.Final = (-(2.0**63), 2.0**63)
#: The bound below which a sheet's number cell, a double, holds a whole number exactly (``flatread._excel._EXACT_INT``).
_EXACT_INT: typing.Final = 2.0**53


#: A number's text whose digits before any exponent are not all zero.
_DIGIT: typing.Final = r"^[^eE]*[1-9]"


def _any_underflowed(text: pl.Expr, value: pl.Expr) -> pl.Expr:
    """Return whether a plain float's *value* is 0.0 where its *text*'s digits before any exponent are not all zero.

    polars reads ``1e-400``, past a float's least, as ``0.0``: a value the file did not write. Only the zeros' text is
    looked at.
    """
    return text.filter(value == 0).str.contains(_DIGIT).any()


def _refuse(wrong: pl.Series, text: pl.Series, column: Column, what: str, numbers: int | pl.Series | str) -> None:
    """Raise ``ReadError`` naming the first cell of *text* where *wrong* holds, which is not *what*."""
    _refused(wrong.fill_null(value=False), text, _shown(column.label), f"a {what}", numbers)


def _refuse_values(
    values: pl.Series, wrong: pl.Series, column: Column, what: str, numbers: int | pl.Series | str
) -> None:
    """Raise ``ReadError`` naming the first value where *wrong* holds, which is not *what*, where it stands."""
    _refused(wrong.fill_null(value=False), values, _shown(column.label), what, numbers)


#: Each msgspec ``Meta`` bound, the polars test a value passes, and how a failure reads.
#: The msgspec ``Meta`` bounds of a text, which a field of another type does not take.
_TEXT_BOUNDS: typing.Final = ("pattern", "min_length", "max_length")
#: The msgspec ``Meta`` keys that document a field (its JSON schema's), which hold no value to anything.
_DOCUMENTS: typing.Final = frozenset({"title", "description", "examples", "extra_json_schema", "extra"})

_BOUNDS: typing.Final[dict[str, tuple[typing.Callable[[pl.Series, typing.Any], pl.Series], str]]] = {
    "ge": (lambda value, bound: value >= bound, "at least"),
    "gt": (lambda value, bound: value > bound, "more than"),
    "le": (lambda value, bound: value <= bound, "at most"),
    "lt": (lambda value, bound: value < bound, "less than"),
    "multiple_of": (lambda value, bound: value % bound == 0, "a multiple of"),
    "min_length": (lambda value, bound: value.str.len_chars() >= bound, "at least this long:"),
    "max_length": (lambda value, bound: value.str.len_chars() <= bound, "at most this long:"),
    "pattern": (lambda value, bound: value.str.contains(str(bound)), "a match for"),
}


def _metas(annotation: object) -> list[msgspec.Meta]:
    """Return every msgspec ``Meta`` in *annotation*, through ``Annotated`` and unions."""
    found: list[msgspec.Meta] = []
    stack = [annotation]
    while stack:
        current = stack.pop()
        if typing.get_origin(current) is typing.Annotated:
            found += [meta for meta in typing.get_args(current)[1:] if isinstance(meta, msgspec.Meta)]
        stack.extend(typing.get_args(current))
    return found
