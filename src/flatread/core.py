"""The base every reader composes on: a body read into its row struct's fields, as a DataFrame or as typed rows.

**The row struct.** A reader is built from a msgspec struct whose fields, in the file's order, name their columns in
``Annotated`` metadata (:mod:`flatread.fields`): a ``Label`` (the header's text), and for a date or time its
``Format``, for a boolean its ``Flag``. Each column takes its field's type: ``str``, ``int``, ``float``, ``bool``, a
date, a time of day, a date and time; a ``NewType`` reads as its base, and a ``Literal`` as its values' type (whole
numbers or text) holding only its values. A field that admits ``None`` may be empty; a field with a default takes it
where its file holds no value; any other empty cell raises. A label the header writes twice is two fields, matched by
place.

**What every reader promises.** :class:`File` checks the frame a format reads: its columns are the struct's fields, in
order, each typed as its field; there is at least one row (unless ``_rows_required`` is false); a float is finite
(unless it is one of ``_non_finite``); a null sits only where its field admits one; a ``Shape``'s text fullmatches; a
``Literal``'s cell is one of its values. A body that fails raises :class:`~flatread.errors.ReadError` naming the column
by its label and the first row that fails, by the file's own number where the reader knows it (a sheet's row, a grid's,
blank rows counted), else by its place under the header from 1; a panic of polars' or fastexcel's Rust code on a body is
a ``ReadError`` too. A struct or switch that describes no readable file raises
:class:`~flatread.errors.LayoutError`, most when the reader is built. :meth:`File.rows` builds the structs from the
checked frame by position, without a second check.

**Composition.** A reader is one class doing one thing, and a format is a subclass naming the pieces it needs, each
overriding one step and calling the next: ``class _Volumes(TrailerCsv[Row], HeadersCsv[Row])``. The switches are
underscored class attributes a subclass sets (``_header = False``), a required one left unset a ``LayoutError`` when the
reader is built (:meth:`File._check_switches`), as is one misspelled (``_quotechar``) or set to a value its annotation
does not admit (``_header = "no"``); the hooks are underscored methods it overrides
(:meth:`File._label` derives a label for a field without one, :meth:`File._format` a ``Format``). Two pieces here
compose with any reader of text cells: :class:`Thousands` reads ``1,782,319`` as its number, and :class:`Carried` fills
a group's label, printed on its first row only, down to the rows below. :class:`Reshaped` reshapes the frame another
reader made, and :class:`TextFile` is the base of every reader whose cells are text.

**Text cells** are typed strictly, as a CSV's are: a whole number or a number (trimmed), ``true`` or ``false`` or a
``Flag``'s words, a date or time exactly as its ``Format`` writes it. In a :class:`TextFile` (an XML, HTML, PDF, report,
found or grid table) a cell holding nothing or only whitespace is no value, and so is one of the reader's
*null_values*, but in a field the format keeps as written (``_as_written``). A ``Format`` may name *alternatives*, each
cell exactly one of them. A two-digit year, ``%y``, reads as ``strptime`` reads it: ``69`` to ``99`` the 1900s, ``00``
to ``68`` the 2000s. A date ``Format`` without a day writes a period: ``%Y`` (or ``%y``) and one of ``%m``, ``%-m``,
``%b``, ``%B`` or ``%q`` (a quarter, 1 to 4), so ``%Y:Q%q`` reads ``2022:Q4``, the quarter's first day, or its last
with ``end=True``. A date written across two columns is one field, its second column named by
:class:`~flatread.fields.Joined`.
"""

import abc
import annotationlib
import datetime as dt
import inspect
import types
import typing
from collections.abc import Collection, Mapping, Sequence
from typing import Final, Literal

import msgspec
import polars as pl

from flatread._columns import (
    _DTYPES,
    _MOMENTS,
    _THOUSANDS,
    Column,
    _address,
    _bare,
    _check_markers,
    _found,
    _fullmatching,
    _literal,
    _marker,
    _moment,
    _panicked,
    _parts,
    _scalar_type,
    _second,
    _temporal,
    _typed,
)
from flatread.errors import (
    EmptyBodyError,
    LayoutError,
    ReadError,
    UnknownLayoutError,
)
from flatread.fields import Cell, Flag, Format, Joined, Label, Shape, Span

__all__ = ["Carried", "Column", "File", "Reshaped", "TextFile", "Thousands"]


def _none_dtype(scalar: object) -> pl.DataType | type[pl.DataType]:
    """Return the polars type a column of *scalar* holds, for one a table lacks: all of it no value."""
    return {**_DTYPES, dt.date: pl.Date, dt.datetime: pl.Datetime("us"), dt.time: pl.Time}[scalar]


def _check_switch(reader: object, switch: str, choices: Collection[object], renamed: Mapping[str, str]) -> None:
    """Refuse *reader*'s *switch* set to none of *choices*, or a switch of *renamed* set under its old name.

    *renamed* maps each old name to what it is now (``_gaps`` to ``_blank_rows = "drop"``): a format that still sets one
    would have it ignored, and read otherwise, so it is refused when built.
    """
    if (value := getattr(reader, switch)) not in choices:
        msg = f"the {type(reader).__name__} format's {switch} is {value!r}, not one of {list(choices)!r}"
        raise LayoutError(msg)
    _check_renamed(reader, renamed)


def _check_renamed(reader: object, renamed: Mapping[str, str]) -> None:
    """Refuse a switch of *renamed* that *reader* sets under its old name, which it would ignore, reading otherwise."""
    if old := [name for name in renamed if hasattr(reader, name)]:
        msg = f"the {type(reader).__name__} format sets {old}, renamed in 7.0: {[renamed[name] for name in old]}"
        raise LayoutError(msg)


#: The msgspec ``Meta`` constraints msgspec checks where it decodes, which a reader does not: it builds each row from
#: its checked frame, by position, so a field naming one would read a value outside it without a word.
_CONSTRAINTS: Final = ("gt", "ge", "lt", "le", "multiple_of", "pattern", "min_length", "max_length", "tz")


def _check_constraints(row: type[msgspec.Struct], field: msgspec.structs.FieldInfo) -> None:
    """Refuse a *field* of *row* whose type names a msgspec ``Meta`` constraint, which no reader checks (above)."""
    stack = [field.type]
    while stack:
        annotation = stack.pop()
        if typing.get_origin(annotation) is typing.Annotated:
            for meta in annotation.__metadata__:
                if not isinstance(meta, msgspec.Meta):
                    continue
                if named := [constraint for constraint in _CONSTRAINTS if getattr(meta, constraint) is not None]:
                    msg = (
                        f"the field {row.__name__}.{field.name}'s msgspec Meta names {named}, which a reader does not"
                        " check: state a text field's pattern as a Shape, its values as a Literal, or check the rows"
                    )
                    raise LayoutError(msg)
        stack.extend(typing.get_args(annotation))


def _check_given(row: type[msgspec.Struct], field: msgspec.structs.FieldInfo, value: object) -> None:
    """Refuse a *value* a format gives *row*'s *field* that is not of its type, which a column would coerce."""
    try:
        msgspec.convert(value, field.type, strict=True)
    except msgspec.ValidationError as e:
        msg = f"the format gives {row.__name__}.{field.name} {value!r}, which is no value of its type: {e}"
        raise LayoutError(msg) from None


def _distance(one: str, other: str) -> int:
    """Return how many edits turn *one* into *other*: a character added, dropped or changed, or two swapped."""
    rows: list[list[int]] = [list(range(len(other) + 1))]
    for i, a in enumerate(one, 1):
        row = [i, *[0] * len(other)]
        for j, b in enumerate(other, 1):
            row[j] = min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + int(a != b))
            if i > 1 and j > 1 and a == other[j - 2] and one[i - 2] == b:
                row[j] = min(row[j], rows[-2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


def _settings(cls: type) -> set[str]:
    """Return the underscored names *cls* sets or annotates as values, not methods: its switches, if flatread's."""
    annotated = annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
    values = {
        name
        for name, value in vars(cls).items()
        if not (inspect.isfunction(value) or isinstance(value, (staticmethod, classmethod, property)))
    }
    names = {name for name in {*annotated, *values} if name.startswith("_") and not name.startswith("__")}
    return names - {"_abc_impl"}  # abc's own cache, in every reader's namespace, is no switch


#: The most edits a name is from a switch it misspells: ``_quote_chr`` is two from ``_quote_char``.
_MISSPELT: Final = 2


def _check_spelling(reader: object) -> None:
    """Refuse a switch *reader*'s format sets under a misspelling of one its pieces read, which it would ignore.

    A name within two edits of a switch of flatread's (``_quotechar`` for ``_quote_char``, ``_trailr``) and no switch
    itself reads nothing: the file is read as if it were unset. A format that keeps a value of its own under such a
    name, for a hook of its own, annotates it in its class (``_header_alone: ClassVar[bool] = True``), and it is kept.
    """
    pieces = [cls for cls in type(reader).__mro__ if cls.__module__.partition(".")[0] == "flatread"]
    switches = set().union(*map(_settings, pieces))
    for cls in type(reader).__mro__:
        if cls in pieces or cls is object:
            continue
        annotated = annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
        for name in sorted(_settings(cls) - switches - annotated.keys()):
            if near := sorted(switch for switch in switches if _distance(name, switch) <= _MISSPELT):
                msg = (
                    f"the {type(reader).__name__} format sets {name}, which none of its pieces reads: is it {near}?"
                    f" (annotate {name} in {cls.__name__} to keep a value of the format's own under that name)"
                )
                raise LayoutError(msg)


def _plain(annotation: object) -> bool:
    """Return whether *annotation* is of booleans, whole numbers, text, ``None`` and ``Literal`` values alone."""
    if annotation in {bool, int, str, types.NoneType, None}:
        return True
    origin = typing.get_origin(annotation)
    if origin is Literal:
        return True
    return origin in {typing.Union, types.UnionType} and all(map(_plain, typing.get_args(annotation)))


def _admitted(annotation: object) -> str:
    """Return what an error says a switch of *annotation* takes: ``one of [...]``, or the kinds it takes."""
    kinds = typing.get_args(annotation) if typing.get_origin(annotation) in {typing.Union, types.UnionType} else ()
    leaves = [*kinds] or [annotation]
    if all(typing.get_origin(leaf) is Literal or leaf in {types.NoneType, None} for leaf in leaves):
        values = [value for leaf in leaves for value in (typing.get_args(leaf) or (None,))]
        return f"one of {values!r}"
    names = [getattr(leaf, "__name__", None) or repr(leaf) for leaf in leaves]
    return "a " + " or ".join("None" if name == "NoneType" else name for name in names)


def _check_values(reader: object) -> None:
    """Refuse a switch of *reader*'s set to a value its piece's annotation does not admit (``"never"``, ``"no"``).

    Only a switch annotated as booleans, whole numbers, text, ``None`` or ``Literal`` values is checked here: one of
    any other kind (a pattern, a collection) is its piece's to check (:meth:`File._check_switches`).
    """
    for cls in type(reader).__mro__:
        if cls.__module__.partition(".")[0] != "flatread":
            continue
        for name, annotation in annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF).items():
            classvar = typing.get_origin(annotation) is typing.ClassVar
            declared = typing.get_args(annotation)[0] if classvar else annotation
            if not name.startswith("_") or not _plain(declared) or not hasattr(reader, name):
                continue
            value = getattr(reader, name)
            try:
                msgspec.convert(value, declared, strict=True)
            except msgspec.ValidationError:
                msg = f"the {type(reader).__name__} format's {name} is {value!r}, not {_admitted(declared)}"
                raise LayoutError(msg) from None


def _first(mask: pl.Series, row_one: int | pl.Series = 1) -> int | None:
    """Return the number of the row where *mask* is first true, its rows numbered by *row_one* (:func:`_found`)."""
    return None if (found := _found(mask, row_one)) is None else found[1]


class File[RowT: msgspec.Struct](abc.ABC):
    """A file's reader, read two ways: :meth:`frame`, a DataFrame of its row struct's fields, and :meth:`rows`.

    Build one per file shape, at import, and share it: a reader holds no state between reads, so one serves every
    body and every thread. A format subclasses a reader of this class's family and implements :meth:`_read`.
    """

    #: Whether the reader checks msgspec ``Meta`` constraints itself (flatread.next's readers do), so none is refused.
    _meta_checked: typing.ClassVar[bool] = False

    #: The float fields that may hold ``NaN`` and infinities as values (SDMX's ``obs_value``); every other float field
    #: is finite, and polars' reading of ``nan``, ``inf`` or an overflowing ``1e400`` as a float is refused there.
    _non_finite: typing.ClassVar[Collection[str]] = ()
    #: Whether a header alone is no file: a format whose header with no rows is an empty answer (SDMX) sets it false,
    #: as does a file that states its row count (a trailer's), which then vouches for a table of none.
    _rows_required: typing.ClassVar[bool] = True
    #: Whether a heading may be written more than once in a long table's header (a CSV's ``Difference`` over each
    #: week), for :class:`~flatread.layout.LongFile`. A CSV then names the column of each repeat by its heading, a NUL
    #: and its count, so the repeats stay apart, and a key field may be the place of its column among the keys, counted
    #: from 1 (an ``int``, where ``_key_count`` names several keys). Without it, a CSV names a repeat as polars does
    #: (``Difference_duplicated_0``), which no key matches.
    _repeats: typing.ClassVar[bool] = False
    #: Whether the format finds a column by its label in the header, so a ``Label`` may name alternatives.
    _by_name: typing.ClassVar[bool] = False
    #: Whether the format reads a field from one cell its file states (a sheet's), so a field may be a ``Cell``'s.
    _by_cell: typing.ClassVar[bool] = False
    #: The field holding each row's own number in the file, as its errors name it, where a format names one: a table
    #: whose rows no label tells apart (GDPNow's rows without a ticker). A reader that knows its rows' numbers (a
    #: sheet's) fills it; the field is a whole number and names no column.
    _numbered: typing.ClassVar[str | None] = None
    #: Fields every row holds as its reader states them, not as its file writes them (the code of the table read):
    #: a format's constructor sets them before :class:`File`'s, and they take no column.
    _given: Mapping[str, object] = types.MappingProxyType[str, object]({})
    #: The labels of the header's columns no field reads, dropped unread wherever they stand: a format whose file writes
    #: a column of prose notes beside its table (``notes``), its own row numbers under an empty header cell (``""``) or
    #: a heading over a group of columns sets them. A sheet's, a delimited file's and a text table's readers drop them.
    _unread: typing.ClassVar[Collection[str]] = ()
    #: The labels of the header's columns no field reads that never hold a value, each repeat listed: a cell holding
    #: one raises, and each is then dropped. A delimited file's and a text table's readers check them (Nasdaq's
    #: ``Filler`` columns, Yahoo's ``Follow`` buttons); a column :attr:`_unread` drops may hold anything.
    _blank_columns: typing.ClassVar[Collection[str]] = ()
    #: The number the file's first row under its header takes in errors, the rows below it counted on: 1, unless a
    #: reader that knows its rows' own numbers sets it (a sheet's reader: the sheet row under its header).
    _row_one: int = 1

    def __init__(self, row: type[RowT]) -> None:
        """Lay out a file of *row*: each field's column, from its ``Annotated`` metadata (see the module).

        Raises ``LayoutError`` for a field without a ``Label`` (unless the format derives one); a ``Format`` on a field
        that is no date or time, with a zone on a date, naming a zone polars does not know, writing a zone in its cells
        (``%z``, ``%Z``), or that polars does not read and write the field's type in (a date's ``%H:%M``); a ``Shape``
        polars' regex engine does not compile (a look-around); a field of a type no column reads, a ``Literal``
        neither all whole numbers nor all text among them; a msgspec ``Meta`` constraint, which no reader checks; a
        keyword-only struct; a ``Flag`` whose words are one; a ``_given`` value not of its field's type; a switch
        misspelled, set to a value its annotation does not admit, or that a piece refuses (:meth:`_check_switches`).
        """
        _check_spelling(self)
        if keyword := [p.name for p in inspect.signature(row).parameters.values() if p.kind is p.KEYWORD_ONLY]:
            msg = f"the fields {keyword} of {row.__name__} are keyword-only, and a reader builds its rows by position"
            raise LayoutError(msg)
        self._row = row
        self._fields = list(row.__struct_fields__)
        # A field's default is its value where its file holds none (an attribute SEC writes only when true).
        self._defaults = {
            field.name: field.default
            for field in msgspec.structs.fields(row)
            if field.default is not msgspec.NODEFAULT and field.default is not None
        }
        self._required = [
            field.name
            for field in msgspec.structs.fields(row)
            if types.NoneType not in typing.get_args(_bare(field.type)) and field.name not in self._defaults
        ]
        if stray := self._given.keys() - set(self._fields):
            msg = f"the format gives {sorted(stray)}, which are no fields of {row.__name__}"
            raise LayoutError(msg)
        fields = msgspec.structs.fields(row)
        for field in fields:
            if not self._meta_checked:
                _check_constraints(row, field)
            if field.name in self._given:
                _check_given(row, field, self._given[field.name])
        columns = [self._column(field) for field in fields if field.name not in self._given]
        # A field written across two columns is read as two text columns, joined into its value by frame().
        self._joined = {
            column.field: (column, joined, written)
            for column in columns
            if (joined := column.joined) is not None and (written := column.written) is not None
        }
        self._columns = [part for column in columns for part in _parts(column)]
        # Each given value typed as its field reads, so ``None`` is not a Null column, nor ``3`` an Int32 one.
        scalars = {field.name: _scalar_type(field.type) for field in fields if field.name in self._given}
        self._given_types = {
            name: _DTYPES[scalar] if scalar in _DTYPES else _temporal(scalar, None) for name, scalar in scalars.items()
        }
        # The type each field's column holds: rows() builds its structs from them unchecked.
        self._dtypes = {
            column.field: _DTYPES.get(column.scalar) or _temporal(column.scalar, column.written) for column in columns
        } | self._given_types
        # The columns frame() checks the cells of beyond their type: a Shape's text, a Literal's values.
        self._bounded = [column for column in columns if column.shape is not None or column.literal is not None]
        # An error names a column by its label, its field's (a Joined field's first).
        self._labeled = {column.field: column.label for column in columns}
        self._check_switches()
        _check_values(self)

    def _check_switches(self) -> None:  # noqa: B027 (a hook each piece with switches extends)
        """Refuse a switch the format leaves unset or sets to describe no file: none, unless a piece has switches.

        Called once :class:`File` has laid out the struct's columns; each piece that has switches checks its own and
        calls ``super()._check_switches()``.
        """

    def _rows_of(self, height: int) -> int | pl.Series:
        """Return how an error numbers the rows of a frame of *height* rows read from the body, as :func:`_found` takes.

        The first row's number, the rest after it (:attr:`_row_one`), unless a reader knows each row's own number in
        the file and the frame is its table (a grid's, whose blank rows are skipped: :class:`TextFile`).
        """
        del height
        return self._row_one

    def _column(self, field: msgspec.structs.FieldInfo) -> Column:
        metadata = typing.get_args(field.type)[1:] if typing.get_origin(field.type) is typing.Annotated else ()
        named = _marker(metadata, Label)
        cell = self._cell_of(field.name, _marker(metadata, Cell))
        # A Cell field takes no column, so its name stands for its label.
        label = named.text if named is not None else field.name if cell is not None else self._label(field.name)
        aliases = named.alternatives if named is not None else ()
        if aliases and not self._by_name:
            msg = f"the field {field.name!r} names Label alternatives, which only a header read by name takes"
            raise LayoutError(msg)
        if label is None:
            msg = f"the field {self._row.__name__}.{field.name} names no column: annotate it with a Label"
            raise LayoutError(msg)
        try:
            scalar = _scalar_type(field.type)
        except LayoutError as e:
            msg = f"the field {field.name!r}: {e}"
            raise LayoutError(msg) from e
        written = _marker(metadata, Format)
        column = Column(
            field.name,
            label,
            scalar,
            self._format(scalar) if written is None else written,
            _marker(metadata, Flag),
            _marker(metadata, Span),
            aliases,
            _marker(metadata, Joined),
            cell,
            _marker(metadata, Shape),
            _literal(field.type),
        )
        _check_markers(column)
        return column

    def _cell_of(self, name: str, stated: Cell | None) -> tuple[int, int] | None:
        """Return the row and column of the cell that states field *name*, where it is a ``Cell``'s, or raise."""
        if stated is not None and not self._by_cell:
            msg = f"the field {name!r} is a Cell's, which only a sheet's reader reads"
            raise LayoutError(msg)
        return None if stated is None else _address(stated.address)

    def _stated_fields(self) -> frozenset[str]:
        """Return the fields a piece states for every row, not read from the table's columns: none, unless one does.

        A trailer's or a title's group, a zip member's or a sheet's name: each piece that states fields adds its own to
        ``super()._stated_fields()``, and every piece that lays out the table's columns (a header's check, a long
        table's record) leaves them out.
        """
        return frozenset[str]()

    def _label(self, name: str) -> str | None:
        """Return the label of field *name*, which names no ``Label``: none, unless a format derives its labels."""
        del name
        return None

    def _joined_header(self) -> bool:
        """Return whether a header cell joins the rows over it by U+001F: no, unless a reader stacks its header."""
        return False

    def _layout(self, header: Sequence[str]) -> Sequence[Column] | None:
        """Return the columns a body whose header is *header* is read as: ``None``, the struct's, unless a long table.

        A :class:`LongFile` lays out a column per key its header names.
        """
        del header
        return None

    def _format(self, scalar: object) -> Format | None:
        """Return how a field of *scalar* that names no ``Format`` is written: none, unless a format derives it."""
        del scalar
        return None

    def _clean(self, cells: pl.Series, column: Column) -> pl.Series:
        """Return *column*'s text *cells* as its type reads them: as written, unless a piece cleans them.

        Only a reader that reads its cells as text (a :class:`TextFile`, a padded or grouped CSV) calls it.
        """
        del column
        return cells

    @abc.abstractmethod
    def _read(self, body: bytes) -> pl.DataFrame:
        """Read *body* into a frame of the row struct's fields, in order, typed as each field, or raise ReadError."""

    def frame(self, body: bytes) -> pl.DataFrame:
        """Read *body* into a DataFrame of the row struct's fields, one row per row of the file, in order.

        Raises :class:`~flatread.errors.ReadError` for a body the format refuses, naming where, and
        :class:`~flatread.errors.LayoutError` for a reader whose columns are not the fields or not typed as them
        (``'2'`` in an ``int`` field), which :meth:`rows` would build structs of unchecked. Both are ``ValueError``.
        A panic of polars' or fastexcel's Rust code (pyo3's ``PanicException``, which is no ``Exception``) on a body
        is a ``ReadError`` too, so a caller catching ``Exception`` catches every failed read.
        """
        try:
            return self._checked(self._join(self._read(body)))
        except BaseException as e:
            if not _panicked(e):
                raise
            msg = f"the body made the reader's Rust code panic, as no file of the format does: {e}"
            raise ReadError(msg) from e

    def _checked(self, frame: pl.DataFrame) -> pl.DataFrame:
        """Return the frame :meth:`_read` read, its given fields and defaults set, checked as :meth:`frame` promises."""
        if self._given:
            frame = frame.with_columns(
                pl.lit(value, self._given_types[name]).alias(name) for name, value in self._given.items()
            )
            frame = frame.select(name for name in self._fields if name in frame.columns)
        if frame.columns != self._fields:
            msg = f"the reader's columns {frame.columns} are not {self._row.__name__}'s fields {self._fields}"
            raise LayoutError(msg)
        # A text field's column may be an Enum of its Literal's values (Treasury's TIC tables type theirs so).
        if wrong := {
            name: str(dtype)
            for name, dtype in frame.schema.items()
            if dtype != self._dtypes[name] and not (isinstance(dtype, pl.Enum) and self._dtypes[name] == pl.String)
        }:
            typed = {name: str(self._dtypes[name]) for name in wrong}
            msg = f"the reader's {wrong} columns are not typed as {self._row.__name__}'s fields {typed}"
            raise LayoutError(msg)
        if self._defaults:
            frame = frame.with_columns(pl.col(name).fill_null(value) for name, value in self._defaults.items())
        if self._rows_required and frame.is_empty():
            msg = "the body is a header and no rows"
            raise EmptyBodyError(msg)
        self._check_cells(frame, self._required)
        for column in self._bounded:
            cells = frame[column.field]
            bounds = []
            if column.shape is not None:
                fits = cells.str.contains(_fullmatching(column.shape))
                bounds.append((fits, f"of its shape {column.shape.pattern!r}"))
            if column.literal is not None:
                bounds.append((cells.is_in(column.literal), f"one of its values {list(column.literal)!r}"))
            for fits, what in bounds:
                if (found := _found(~fits.fill_null(value=True), self._rows_of(frame.height))) is not None:
                    place, row = found
                    msg = f"the {column.label!r} cell {cells[place]!r} is not {what}: row {row}"
                    raise ReadError(msg, row=row, label=column.label)
        return frame

    def _join(self, frame: pl.DataFrame) -> pl.DataFrame:
        """Return *frame* with each field written across two columns read from their text, joined (see ``Joined``)."""
        for field, (column, joined, written) in self._joined.items():
            second = _second(field)
            half = frame[field].is_null() != frame[second].is_null()
            rows = self._rows_of(frame.height)
            if (at := _first(half, rows)) is not None:
                msg = (
                    f"row {at} holds one of the {column.label!r} and {joined.label!r} cells, which write one value"
                    " together: both hold it, or neither"
                )
                raise ReadError(msg)
            text = pl.select(pl.concat_str(frame[field], frame[second], separator=joined.separator)).to_series()
            value = _moment(text.alias(column.label), _temporal(column.scalar, written), written, rows)
            frame = frame.with_columns(value.alias(field)).drop(second)
        return frame

    def _check_cells(self, frame: pl.DataFrame, required: Collection[str], among: pl.Series | None = None) -> None:
        """Refuse a float in *frame* that is not finite (unless the format writes them) or a null in *required*.

        With *among*, a mask of *frame*'s rows, only those rows are checked (a long table's records that hold values).
        One pass says whether any column fails; only then is each failing column's first row found. An error names
        each column by its label (a column no field labels, a long table's key, by its name).
        """
        checked = pl.lit(value=True) if among is None else pl.lit(among)
        floats = [name for name, dtype in frame.schema.items() if dtype == pl.Float64 and name not in self._non_finite]
        tests = [
            *(("infinite", name, ~pl.col(name).is_finite() & checked) for name in floats),
            *(("empty", name, pl.col(name).is_null() & checked) for name in required),
        ]
        if not tests:
            return
        anywhere = frame.select(test.any().alias(str(at)) for at, (_, _, test) in enumerate(tests)).row(0)
        failed: dict[str, dict[str, int]] = {"infinite": {}, "empty": {}}
        rows = self._rows_of(frame.height)
        for (kind, name, test), failing in zip(tests, anywhere, strict=True):
            if failing and (at := _first(frame.select(test).to_series(), rows)) is not None:
                failed[kind][self._labeled.get(name, name)] = at
        if infinite := failed["infinite"]:
            row = min(infinite.values())
            msg = f"the {list(infinite)} columns hold NaN or an infinity, which is no number here: row {row}"
            raise ReadError(msg, row=row)
        if empty := failed["empty"]:
            msg = (
                f"the {list(empty)} columns have an empty cell, a short row or no column, and every cell holds a value:"
                f" row {min(empty.values())}"
            )
            raise ReadError(msg)

    def rows(self, body: bytes) -> list[RowT]:
        """Read *body* into typed rows: :meth:`frame`'s rows, one struct a row, raising as :meth:`frame` does."""
        # By position: frame() checked its columns are the struct's fields, in order, already typed. A column a list
        # each, zipped by map in C: about twice as fast as polars' iter_rows.
        return list(map(self._row, *(column.to_list() for column in self.frame(body).iter_columns()), strict=True))


class Thousands[RowT: msgspec.Struct](File[RowT]):
    """A table whose numbers are written with thousands separators (``1,782,319``), each read as its number.

    It cleans the cells of a reader that reads them as text, listed after it
    (``class _Volumes(Thousands[RowT], ReportFile[RowT])``): each number cell holding a comma must be grouped so.
    """

    @typing.override
    def _clean(self, cells: pl.Series, column: Column) -> pl.Series:
        cells = super()._clean(cells, column)
        if column.scalar not in {int, float}:
            return cells
        grouped = cells.str.contains(",", literal=True)
        wrong = (grouped & ~cells.str.contains(_THOUSANDS)).fill_null(value=False)
        if (found := _found(wrong, self._rows_of(cells.len()))) is not None:
            place, row = found
            msg = f"the {column.label!r} cell {cells[place]!r} is not a number grouped in thousands: row {row}"
            raise ReadError(msg, row=row, label=column.label)
        return cells.str.replace_all(",", "", literal=True)


class Carried[RowT: msgspec.Struct](File[RowT]):
    """A table that prints a group's label on its first row only (a class over its exchanges, a sector over its rows).

    Each of :attr:`_carried`'s fields, where a row leaves it empty, is the row's above. It reads by the reader listed
    after it (``class _ByClass(Carried[RowT], ReportFile[RowT])``); a carried field still empty, on the table's first
    row, is refused as any empty cell is. A :class:`~flatread.layout.LongFile` checks the cells it reads before
    anything after it fills them, so it is listed before this piece (``class _Long(LongFile[RowT], Carried[RowT],
    CsvFile[RowT])``). Raises ``LayoutError``, when built, for :attr:`_carried` unset or empty, naming a field that is
    not the struct's or one its reader gives, or composed before a ``LongFile``.
    """

    #: The fields a group's first row writes and the rows below it leave empty; a format's subclass sets them.
    _carried: typing.ClassVar[Collection[str]]

    @typing.override
    def _check_switches(self) -> None:
        super()._check_switches()
        if not getattr(self, "_carried", ()):
            msg = f"{type(self).__name__} is Carried, so it names _carried, the fields it carries down"
            raise LayoutError(msg)
        if stray := set(self._carried) - set(self._fields) | set(self._carried) & self._given.keys():
            msg = f"the format carries {sorted(stray)} down, which are no fields of {self._row.__name__} its file holds"
            raise LayoutError(msg)
        # core lies under flatread.layout, so LongFile is known here by its name alone.
        mro = type(self).__mro__
        after = {f"{cls.__module__}.{cls.__qualname__}" for cls in mro[mro.index(Carried) :]}
        if "flatread.layout.LongFile" in after:
            msg = (
                f"{type(self).__name__} lists Carried before LongFile, which checks the cells before Carried fills"
                " them: list LongFile first, then Carried, then the reader"
            )
            raise LayoutError(msg)

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        frame = super()._read(body)
        if stray := set(self._carried) - set(frame.columns):
            msg = f"the format carries {sorted(stray)} down, which its reader reads no column of"
            raise LayoutError(msg)
        return frame.with_columns(pl.col(*self._carried).forward_fill())


class TextFile[RowT: msgspec.Struct](File[RowT]):
    """A table whose cells are text, typed strictly by its row struct's fields: an XML table's, an HTML table's.

    A format reads a body into its text cells (:meth:`_cells`), and each is typed as a CSV's cell is: a whole number
    or a number trimmed, a boolean ``true`` or ``false`` or its ``Flag``'s words, a date or time by its ``Format``. A
    cell holding nothing or only whitespace is no value, and so is a cell that is, once cleaned (:meth:`_clean`), one
    of the reader's *null_values*; neither holds for a field the format names in :attr:`_as_written`, whose cells are
    kept as the format read them (an empty name SEC's index writes is ``""``).

    An error names a row by its place among the table's rows, the first under the header row 1, unless the format's
    :meth:`_cells` notes each row's own number in the file (:meth:`_number_rows`: a grid's, whose blank rows it skips).
    """

    #: The fields whose text is kept as written, whitespace and empty text included; a format's subclass sets them.
    _as_written: typing.ClassVar[Collection[str]] = ()
    #: Whether this reader is the copy :meth:`frame` reads one body with, which notes its rows' numbers.
    _reading: bool = False
    #: The number in the file of each row of the cells :meth:`_cells` last read on this copy, where it noted them.
    _row_numbers: pl.Series | None = None

    def __init__(self, row: type[RowT], *, null_values: Collection[str] = ()) -> None:
        """Lay out a table of *row*: each field names its column with a :class:`~flatread.fields.Label`.

        *null_values* are the format's words for no value (``n.a.``, ``ND``): a cell that is one, once cleaned, holds
        none. Raises ``LayoutError`` for a date or time field without the :class:`~flatread.fields.Format` its text is
        written in, or what :class:`File` refuses.
        """
        super().__init__(row)
        for column in self._columns:
            if column.scalar in _MOMENTS and column.written is None:
                msg = f"the field {column.field!r} needs the Format its text is written in"
                raise LayoutError(msg)
        self._labels = [column.label for column in self._columns]
        self._null_values = list(null_values)

    @typing.override
    def frame(self, body: bytes) -> pl.DataFrame:
        # A copy of this reader reads the body, so the rows' numbers it notes are this read's alone: the reader is
        # shared, by every thread.
        reading = object.__new__(type(self))
        vars(reading).update(vars(self), _reading=True)
        return super(TextFile, reading).frame(body)

    def _number_rows(self, numbers: pl.Series) -> None:
        """Note *numbers*, the number in the file of each row of the cells :meth:`_cells` is reading, errors' rows.

        A source that skips rows (a grid's blank ones) calls it from :meth:`_cells`; on the reader a read's copy is
        made from, outside a read, it does nothing.
        """
        if self._reading:
            self._row_numbers = numbers

    @typing.override
    def _rows_of(self, height: int) -> int | pl.Series:
        numbers = self._row_numbers
        # A frame of another height is no table the source numbered (a zip's parts concatenated, a long table).
        return numbers if numbers is not None and numbers.len() == height else super()._rows_of(height)

    @abc.abstractmethod
    def _cells(self, body: bytes) -> pl.DataFrame:
        """Read *body* into a String frame of its cells, one column per header label, in order, or raise ReadError."""

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        text = self._cells(body)
        rows = self._rows_of(text.height)
        unread = {*self._unread, *self._blank_columns} - set(self._labels)
        dropped = [label for label in text.columns if label in unread]
        for label in (label for label in dropped if label in self._blank_columns):
            if (found := _found(text[label].str.strip_chars().fill_null("") != "", rows)) is not None:
                place, row = found
                msg = f"the {label!r} column holds {text[label][place]!r}, and it never holds a value: row {row}"
                raise ReadError(msg, row=row, label=label)
        text = text.drop(dropped)
        columns = self._columns if (layout := self._layout(text.columns)) is None else layout
        if text.columns != (labels := [column.label for column in columns]):
            msg = f"the header {text.columns} is not {labels}"
            raise UnknownLayoutError(msg)
        # A cell holding nothing, or only whitespace, holds no value, but for a field the format keeps as written.
        written = [column.label for column in columns if column.field in self._as_written]
        blank = pl.col(pl.String).exclude(*written) if written else pl.col(pl.String)
        text = text.with_columns(pl.when(blank.str.strip_chars() != "").then(blank))
        typed = []
        for column in columns:
            cells = self._clean(text[column.label], column)
            nulls = list(dict.fromkeys(["", *self._null_values]))  # polars' replace takes no word twice
            cells = cells if column.field in self._as_written else cells.replace(nulls, None)
            typed.append(_typed(column, cells, f"{column.label!r} cell", rows))
        return pl.DataFrame(typed)


def _stated(column: Column, text: str | None, rows: int, what_cell: str) -> pl.Series:
    """Return *column*'s value on each of *rows* rows, from the *text* its file states once, typed as :func:`_typed`.

    The one step for every value a file states for many rows: a trailer's or a title's group, a member's or a sheet's
    name.
    """
    return _typed(column, pl.Series(column.field, [text], pl.String), what_cell).new_from_index(0, rows)


def _repeated(labels: Sequence[str], name: str, first: int, *, empties: bool = False) -> list[str]:
    """Return the names a reader gives a header of *labels*: each repeat of a label *name*, numbered from *first*.

    *name* is formatted with the label and the repeat's number; an empty label (a sheet's empty header cell) stays,
    unless the reader numbers those too (*empties*, polars').
    """
    seen: dict[str, int] = {}
    named = []
    for label in labels:
        repeats = seen[label] = seen.get(label, -1) + 1
        named.append(name.format(label=label, n=repeats - 1 + first) if repeats and (label or empties) else label)
    return named


class Reshaped[RowT: msgspec.Struct](File[RowT]):
    """A table its inner reader reads (a struct of the file's own columns), made the row's fields by :meth:`_shape`.

    A format reads a file whose rows are not yet its struct's (read long, then each column's month named; a block of
    outcome columns unpivoted) with an inner reader of the file's shape and a :meth:`_shape` that reshapes its frame.
    The inner reader checks the file; the shape checks what only the whole table shows. :class:`File` then checks the
    shaped frame is the row's fields, in order, typed. Unlike :class:`LongFile`, which reads a wide table long itself,
    this reshapes a frame another reader made.
    """

    def __init__(self, row: type[RowT], inner: File[typing.Any]) -> None:
        """Read a file of *row* as *inner* reads it, then shaped; *row*'s fields name no columns of their own."""
        super().__init__(row)
        self._inner_reader = inner

    @typing.override
    def _label(self, name: str) -> str | None:
        return name  # the inner reader lays out the columns: these are its frame's

    def _shape(self, frame: pl.DataFrame) -> pl.DataFrame:
        """Return the inner reader's *frame* as the row's fields: as read, unless a format reshapes it, or raise."""
        return frame

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        return self._shape(self._inner_reader.frame(body))
