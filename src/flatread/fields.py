"""A row struct field's markers for its flat file — stdlib only, so a ``models.py`` names them without importing polars.

A field of a reader's row struct says, in ``Annotated``, where its value
comes from and how its text is read: :class:`Label`, the header label of its column (``Annotated[float,
Label("WK_RPX_CNT")]``), and, for a date or a time, :class:`Format`, the format the file writes it in
(``Annotated[dt.date, Label("WK_ENDING"), Format("%m-%d-%Y")]``), and for a boolean :class:`Flag`, its words; a date
written across two columns (a month's name and its year) names the second with :class:`Joined`. A file whose labels a
format derives (ECB's, the field name upper-cased) needs no ``Label``. A fixed-width file's field gives
its column's position, :class:`Span` (``Annotated[int, Label("FIRM"), Span(22, 31)]``), and an HTML page's field read
from a link, :class:`Link` (``Annotated[str, Label("File"), Link()]``); a float field that holds NaN and the infinities,
:class:`NonFinite` (in the file's own words, where it names them), a sheet's number field whose cells may be stored as
text, :class:`NumberText`, and a group's label written on its first row alone, :class:`Carried`; a field no cell holds,
each row's number, :class:`Numbered`; an unquoted file's text field that may hold its separator, :class:`Spilled`; and
an SDMX series' field read from its annotation of a type, :class:`Annotation`. msgspec ignores the metadata: the
struct's JSON keys stay its field names.

Each marker is a frozen dataclass, equal to a marker of its kind and settings alone and hashable, a setting given as a
list held as a tuple: a marker's one required setting is given first or by name (``Label("Date")``), and every other by
name (``Label("Date", alternatives=("Day",))``, ``Flag(true="Y", false="N")``), but for ``Span``'s *start* and *end*,
one range given first, as ``slice`` takes them (``Span(0, 4)``).
"""

import dataclasses
import typing
from collections.abc import Sequence
from typing import Literal

if typing.TYPE_CHECKING:
    from _typeshed import DataclassInstance

__all__ = [
    "Annotation",
    "AsWritten",
    "Carried",
    "Cell",
    "Flag",
    "Format",
    "Joined",
    "Label",
    "Link",
    "NonFinite",
    "NumberText",
    "Numbered",
    "Span",
    "Spilled",
]


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class AsWritten:
    """A field whose every cell is its text exactly as the file writes it.

    No cell is blanked or trimmed: a cell of spaces is that text, a word for no value that word. A cell its format
    stored as a number, a boolean or a moment (a sheet's) is read as its text, where a text field otherwise refuses
    one, so a sheet's ``7`` is never ``"7"`` without a word, and a CUSIP or ZIP code stored as a number does not lose
    its leading zeros unnoticed. A field that is no text is typed from its cells as written: no cleaner cleans them,
    and a word for no value is that word, which its type refuses.
    """


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class NonFinite:
    """A float field whose cells may be NaN or an infinity: an SDMX value, a ratio.

    Its text is read as polars reads a float: ``nan`` and ``inf`` or ``infinity`` in any case, signed or not, and a
    number past a float's range (``1e999``) as an infinity. Every other float field refuses them, naming the row.

    A file that writes them in words of its own names them, as a ``Flag`` names a boolean's: *nan*, *inf* and
    *minus_inf* are its words for NaN, the infinity and the negative one (SDMX-CSV's ``NonFinite(nan="NaN",
    inf="INF", minus_inf="-INF")``), each read as its value, and any other text read as one of them (``inf``,
    ``1e999``) is refused as no number, naming the row, as is one the file has no word for; such a file writes each
    number exactly, so a cell of spaces alone, which another float field reads as no value, is refused too, unless a
    cleaner empties it (``Padded()``). A word is a spelling polars reads as its value, exactly, and none of the
    reader's words for no value. A field that is no float, a word that is none of its value's, or a word under
    ``Sheet`` (a sheet stores its numbers, so it writes no word for one) raises ``LayoutError`` when the reader is
    built.
    """

    nan: str | None = None
    inf: str | None = None
    minus_inf: str | None = None

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class NumberText:
    """A number field whose cells a sheet may store as text: ``' 1.03'`` beside ``0.60``.

    Each text cell is read as its text's number, strictly: an int's is digits after an optional ``-``, of 64 bits; a
    float's a decimal (``-1.03``, ``.5``; no exponent, ``nan`` or ``inf``). A sheet that writes every figure so marks
    each of its number fields; with ``cells=[Padded()]``, a number padded with spaces reads too. Every other number
    field still refuses a text cell. A field that is no int or float, or one read by a format other than ``Sheet``
    (only a sheet stores a cell's kind), raises ``LayoutError`` when the reader is built.
    """


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Carried:
    """A group's label written on its first row alone (a sector over its holdings).

    Where a row leaves the field empty, it takes the value of the row above: its text is filled once cleaned and
    shaped, before it is typed. A carried field still empty on the table's first row is refused as any empty cell
    is, unless it admits ``None``. A ``Cell`` field, one cell for every row, carries nothing: it raises
    ``LayoutError`` when the reader is built.
    """


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Numbered:
    """A field no cell holds, each row's number: ``Annotated[int, Numbered(of="file")]``.

    *of* ``"file"`` is the row's number in the file, as an error names it: its row in a sheet and its line in a text
    file, a row's first where a quoted cell runs over several. *of* ``"table"`` is its place among the table's rows as
    its finder found them, the first *start*; a part of a table read in parts (``every``) is a table of its own. A long
    table's rows read from one row of the file share its number and its place, whichever rows the shape drops or however
    it orders them. The field is an ``int`` and takes no other marker, once, and a whole *start* is a table's; otherwise
    the reader raises ``LayoutError`` when it is built.
    """

    of: Literal["file", "table"] = dataclasses.field(kw_only=False)
    start: int = 1

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Spilled:
    """A text field an unquoted file may write its separator in (SEC's ``BAM| ENTMT INC``).

    A row wider than the header holds its surplus cells in the field: the cells from the header's place of its label on,
    one more for each the row is wider, are its text, joined back by the separator. A row as wide as the header, or
    narrower, reads as any row does, and a header that lacks the label raises ``UnknownLayoutError``. One field of a
    struct spills, a ``str`` a column holds, read by a ``Csv`` that quotes nothing (``quote=None``) under a finder that
    cuts its table below a header line (``Header``, ``Preamble``, ``Titled``, ``Noted``, or a ``Given``, ``Sectioned``
    or ``Trailer`` over one); otherwise the reader raises ``LayoutError`` when it is built.
    """


def _held(marker: DataclassInstance) -> None:
    """Hold each of *marker*'s settings given as a sequence (a list) as a tuple, so it hashes and none can change it.

    A text, or a value of another kind, is kept as given. The reader refuses a setting its annotation does not admit
    when it is built, naming it: ``Flag(true=["Y"], false=["N"])`` hashes, held as ``('Y',)`` and ``('N',)``.
    """
    for field in dataclasses.fields(marker):
        if isinstance(value := getattr(marker, field.name), Sequence) and not isinstance(value, (str, bytes, tuple)):
            object.__setattr__(marker, field.name, tuple(value))


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Label:
    """A field's column: the label its file writes in the header (``""``: a sheet's header cell that is empty).

    A nested XML document's field gives the XPath from its record to its node instead (``@id``, ``../statedistrict``).

    *alternatives* are other words some of a file's headers write the same column in (SEC's ``file_no`` for
    ``file_number``); only a header read by name (:class:`flatread.Named`) takes them.
    """

    text: str = dataclasses.field(kw_only=False)
    alternatives: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Format:
    """How a date or time field's cells are written: their *format* and, for a time, its zone.

    A *format* is chrono's dialect, as polars reads it (``%-m`` a month unpadded, ``%e`` a day padded with a space), but
    for ``%f``, read as Python writes it: six digits of a second (chrono's ``%6f``; its own ``%f`` is nine). A cell is
    exactly what its format writes for its value (``1/2/2026`` is no ``%m/%d/%Y``), and a month's name is matched as
    written (``%b`` reads ``Jan``, so a file writing ``JAN`` needs a cleaner first).

    *time_zone* is the zone a file writes every time of the column in, with no zone in the cells
    (``Format("%m/%d/%Y %-I:%M:%S %p", time_zone="UTC")``): the time is read as aware, in that zone, a zone of the
    time zone database polars reads. A format writing a zone in the cell (``%z``, ``%Z``) is refused, as is one that
    writes what its field has not (a date's ``%H:%M``). *alternatives* are other formats the same column is written in,
    cell by cell (``Format("%m/%d/%Y", alternatives=("%-m/%-d/%Y",))`` for a file that pads its dates but for a few):
    each cell must be exactly one of them.

    A date written as a quarter uses ``%q``, the quarter's number 1 to 4, beside ``%Y`` and literal text alone
    (``Format("%YQ%q")`` for ``2026Q1``, ``Format("%Y: Q%q")`` for ``2026: Q2``): the date is the quarter's first day.
    A year may be written in two digits, ``%y`` (``Format("%b-%y")`` for ``Jan-21``, ``Format("%m/%d/%y")``), as
    ``strptime`` reads it (``69`` to ``99`` the 1900s, the rest the 2000s). *end* reads a period as its last day
    instead (``Format("%Y:Q%q", end=True)``: ``2026:Q2`` is 2026-06-30), for a file that dates a period by its end.
    A ``Format`` that is no format of its field raises ``LayoutError`` when the reader is built.
    """

    format: str = dataclasses.field(kw_only=False)
    time_zone: str | None = None
    alternatives: tuple[str, ...] = ()
    end: bool = False

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Joined:
    """A date written across two columns: its own ``Label``'s cell, then *label*'s, read as one text by its Format.

    The two cells are joined by *separator* (``Annotated[dt.date, Label("Index Month"), Joined("Index Year"),
    Format("%B %Y")]`` reads ``January`` and ``2022`` as ``January 2022``); the second column is the field's too, so it
    has no field of its own. Both cells hold a value, or neither does.
    """

    label: str = dataclasses.field(kw_only=False)
    separator: str = " "

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Flag:
    """How a boolean field's cells are written: its words for true and for false (``Flag(true="Y", false="N")``).

    Without one, a boolean column is ``true`` and ``false``.
    """

    true: str
    false: str

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Span:
    """Where a fixed-width file's column sits on each line: characters *start* up to *end*, as Python slices count.

    The two are one range, given first, as ``slice`` takes them: ``Span(0, 4)``.
    """

    start: int = dataclasses.field(kw_only=False)
    end: int = dataclasses.field(kw_only=False)

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Link:
    """An HTML field whose value is its cell's link: the ``href`` of the cell's one ``<a>``, or the cell's own.

    A cell with no link, or a link with no ``href``, holds no value; one with several raises.

    Only an HTML reader (:class:`flatread.Html`, :class:`flatread.HtmlRecords`) reads it: under another format, the
    reader raises ``LayoutError`` when it is built.
    """


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Annotation:
    """An SDMX series' field read from its annotation of the type *type*: its ``AnnotationText``.

    ``Annotated[str, Annotation("Short Description")]``, where the series' other fields are its attributes. Only
    ``Sdmx(rows="series")`` reads it: each series carries its struct's annotations, exactly those, in the order the
    struct lists them. One under any other format, or ``Sdmx``'s observations, raises ``LayoutError`` when the reader
    is built, as does one on the struct's first field, the series' key, which is an attribute.
    """

    type: str = dataclasses.field(kw_only=False)

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class Cell:
    """A sheet's field that one cell states for every row, as Excel names the cell (``"I1"``).

    A date over the table, the code atop a column: the field takes no column, and only a sheet reader
    (:class:`flatread.Sheet`) reads it, typed as a cell of its column would be.
    """

    address: str = dataclasses.field(kw_only=False)

    def __post_init__(self) -> None:
        """Hold each setting given as a list as a tuple."""
        _held(self)
