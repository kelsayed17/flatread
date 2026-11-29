"""A workbook opened safely, each sheet's span bounded before it loads; BIFF3 and BIFF4 read through xlrd."""

import contextlib
import datetime as dt
import html
import io
import re
import struct
import typing
import zipfile
from collections.abc import Collection, Generator, Iterable, Iterator, Mapping
from typing import Final

import fastexcel
import polars as pl
import xlrd
from xlrd import compdoc

from flatread._columns import _panicked
from flatread._zip import _UNZIP_ERRORS, _inflated, _listed_once
from flatread.errors import CorruptArchiveError, ReadError, UnknownLayoutError

#: A boolean cell as fastexcel writes it as text.
_BOOLEAN_CELLS: Final = ("true", "false")


#: The bound below which a number cell's whole number is the one written: a cell is a double, so ``9007199254740993``
#: (2**53 + 1) written in its XML loads as 2**53. One at the bound or past it in an ``int`` field is refused, not read
#: as some other number.
_EXACT_INT: Final = 2.0**53


def _whole(numbers: pl.Series) -> pl.Series:
    """Return whether each of *numbers*, floats, is a whole number an ``int`` field reads exactly: below 2**53."""
    return (numbers == numbers.floor()) & (numbers.abs() < _EXACT_INT)


def _failed(e: BaseException) -> bool:
    """Return whether *e* is fastexcel's failure to read a body: its own error, or a panic of calamine's Rust code.

    A panic is known as :func:`flatread.core._panicked` knows one, as every reader here knows it.
    """
    return isinstance(e, fastexcel.FastExcelError) or _panicked(e)


@contextlib.contextmanager
def _loading(what: str) -> Generator[None]:
    """Run fastexcel's calls on a body, its failure (:func:`_failed`) raised as a ReadError: *what*, then the error."""
    try:
        yield
    except BaseException as e:
        if not _failed(e):
            raise
        msg = f"{what}: {e}"
        raise ReadError(msg) from e


#: The most cells a sheet may span, its rows by its columns, and the most columns: calamine builds a sheet's whole span
#: as one dense grid, about 33 bytes a cell and more a column (a 200 KB ``.xls`` with one cell moved to row 65,536 and
#: column 256 took 860 MB, a 1.4 KB ``.xlsx`` with a cell at J1000000 567 MB), so a span past them is refused before a
#: load. 2^23 cells is 1,048,576 rows by 8 columns, 4,000 times the largest real sheet among the tests' (2,006 cells);
#: 16,384 columns is Excel's own limit. An ``.xls`` sheet's span runs from its first filled cell to its last, an
#: ``.xlsx`` sheet's from A1 to its last cell reference (a cell written empty, ``<c r="Z9"/>``, counts too).
_SPAN_MAX: Final = 2**23
_COLUMNS_MAX: Final = 16_384


#: An Excel 97 or 95 workbook's opening, a compound document's; the BIFF records of a cell calamine reads (a BLANK's or
#: MULBLANK's it does not), each opening with its row and column; MULRK, whose last column ends it; a sheet's BOF.
_COMPOUND: Final = bytes.fromhex("d0cf11e0a1b11ae1")
_BIFF_CELLS: Final = frozenset({0x0006, 0x00D6, 0x00FD, 0x0203, 0x0204, 0x0205, 0x027E})
_MULRK: Final = 0x00BD
_BOF: Final = 0x0809


def _refuse_span(rows: int, columns: int) -> None:
    """Raise ReadError for a sheet of *rows* by *columns*, past :data:`_SPAN_MAX` cells or :data:`_COLUMNS_MAX`."""
    if rows > 0 and (columns > _COLUMNS_MAX or rows * columns > _SPAN_MAX):  # a sheet of no cell spans none
        msg = (
            f"a sheet of the workbook spans {rows} rows by {columns} columns, past the {_SPAN_MAX} cells and"
            f" {_COLUMNS_MAX} columns a sheet is read to"
        )
        raise ReadError(msg)


def _check_xls_span(body: bytes) -> None:
    """Refuse an Excel 97 or 95 workbook *body* one of whose sheets spans past :data:`_SPAN_MAX` or its columns.

    A sheet's span runs from its first filled cell to its last, as calamine builds it (a BLANK cell is none).
    """
    try:
        document = compdoc.CompDoc(body, logfile=io.StringIO())
        stream = document.get_named_stream("Workbook") or document.get_named_stream("Book")
    # xlrd's checks of a corrupt document are its own error, struct's, a lookup's or an assert.
    except (compdoc.CompDocError, struct.error, LookupError, ValueError, AssertionError) as e:
        msg = f"the body is not a readable Excel workbook: {e!r}"
        raise ReadError(msg) from e
    if stream is None:  # no workbook in it, which fastexcel refuses
        return
    unpack, at, end = struct.Struct("<HHHH").unpack_from, 0, len(stream)
    spans: list[tuple[int, int]] = []
    low_row = low_column = 1 << 16
    high_row = high_column = -1
    while at + 8 <= end:
        kind, size, row, column = unpack(stream, at)
        at += 4 + size
        if kind == _BOF:  # a sheet's records begin
            spans.append((high_row - low_row + 1, high_column - low_column + 1))
            low_row = low_column = 1 << 16
            high_row = high_column = -1
        elif kind in _BIFF_CELLS or (kind == _MULRK and at <= end):
            last = int.from_bytes(stream[at - 2 : at], "little") if kind == _MULRK else column
            low_row, high_row = min(low_row, row), max(high_row, row)
            low_column, high_column = min(low_column, column), max(high_column, last)
    spans.append((high_row - low_row + 1, high_column - low_column + 1))
    for rows, columns in spans:
        _refuse_span(rows, columns)


#: An ``.xlsx`` part's tags that place a sheet's cells, ``<row>`` and ``<c>`` (with a namespace prefix or not), each
#: with its attributes, quoted values whole; an attribute; a cell reference (calamine reads ``j9`` as ``J9``).
_PLACING_TAG: Final = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?(row|c)(?![\w.:-])((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>")
_ATTRIBUTE: Final = re.compile(rb"([\w.:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
_CELL_REFERENCE: Final = re.compile(rb"([A-Za-z]+)([0-9]+)")
#: A workbook's ``<sheet>`` tag and a relationships part's ``<Relationship>``, each with its attributes.
_SHEET_TAG: Final = re.compile(rb"<(?:[\w.-]+:)?sheet(?![\w.:-])((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>")
_RELATIONSHIP_TAG: Final = re.compile(rb"<(?:[\w.-]+:)?Relationship(?![\w.:-])((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>")


def _unplaced(letters: int | None, digits: int | None) -> str:
    """Return a regex found in a sheet part where a ``<c>`` is not placed by a reference of *letters* and *digits*.

    It finds a ``<c>`` (with a namespace prefix or not) that does not open on ``r="``, a reference, and its closing
    quote, the reference of at most *letters* letters and *digits* digits (any number, for ``None``), and one that
    writes a second ``r`` attribute after it, its tag's quoted values skipped whole. A part it is not found in places
    each cell at its reference. It errs only towards finding: a ``<c>`` spaced otherwise is found too.
    """
    name = "[A-Za-z]+" if letters is None else f"[A-Za-z]{{1,{letters}}}"
    number = "[0-9]+" if digits is None else f"[0-9]{{1,{digits}}}"
    longer = "" if letters is None else f"|[A-Za-z]{{{letters + 1}}}"
    more = "" if digits is None else f"|[0-9]{{{digits + 1}}}"
    second = r"""(?:(?:[^>"']|"[^"]*"|'[^']*')*["'\s])?r\s*="""
    reference = rf'(?:[^A-Za-z]|{name}(?:[^A-Za-z0-9]|{number}(?:[^0-9"]|"{second}){more}){longer})'
    return rf'[:<]c(?:[/>]|\s(?:[^r]|r(?:[^=]|=(?:[^"]|"{reference}))))'


#: The quick bounds of a sheet part's span, each its rows and columns where every cell is placed by a reference of at
#: most so many letters and digits (:func:`_unplaced`): one letter and five digits, 99,999 rows by 26 columns; two and
#: four, 9,999 rows by 702 columns. Each is past no bound of :func:`_refuse_span`.
_QUICK_SPANS: Final = ((_unplaced(1, 5), (99_999, 26)), (_unplaced(2, 4), (9_999, 702)))
_UNREFERENCED: Final = _unplaced(None, None)
_REFERENCE: Final = r'[:<]c r="([A-Za-z]+)([0-9]+)"'
#: How much of a part the scan inflates at once, which a tag cannot span: a chunk ends before its last ``<``.
_CHUNK: Final = 1 << 22


def _column_letters(at: int) -> str:
    """Return the letters that name sheet column *at* (0 is ``A``, 26 ``AA``)."""
    letters, number = "", at + 1
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


#: The day fastexcel reads Excel's serial 60 as, serial 59's: Excel's 1900 date system counts a 1900-02-29 there, a day
#: no calendar has.
_DAY_59: Final = dt.date(1900, 2, 28)


def _refuse_day_60(
    workbook: typing.Any,  # noqa: ANN401 (fastexcel's workbook, which fastexcel types loosely)
    name: str,
    places: Mapping[str, int],
    *,
    kinds: pl.DataFrame,
    moments: pl.DataFrame,
) -> None:
    """Refuse a date cell of sheet *name* on Excel's serial 60, 1900-02-29, as xlrd's reading of a BIFF one is refused.

    fastexcel reads it as serial 59's day, 1900-02-28, so a column whose moment cells hold that day is loaded once more,
    as durations, its cells' serials; any other costs nothing. *places* is each grid column's place in the sheet (``A``
    is 0), and *kinds* and *moments* are the grid's. A 1904 workbook's serial 60 is 1904-03-01, which loads nothing.
    """
    near = [c for c in places if ((kinds[c] == "moment") & (moments[c].dt.date() == _DAY_59)).any()]
    if not near:
        return
    with _loading(f"the workbook's {name!r} sheet will not load its dates"):
        serials = workbook.load_sheet(
            name,
            header_row=None,
            skip_rows=0,
            use_columns=[places[c] for c in near],
            dtypes={places[c]: "duration" for c in near},
        ).to_polars()
    if serials.shape != (kinds.height, len(near)):
        msg = f"the {name!r} sheet's duration load is {serials.shape}, not {(kinds.height, len(near))}"
        raise ReadError(msg)
    for c, serial in zip(near, serials.iter_columns(), strict=True):
        # A date cell alone: fastexcel loads a number cell as no duration, and the datetime load as a moment.
        if (day_60 := (kinds[c] == "moment") & (serial.dt.total_days() == 60)).any():  # noqa: PLR2004 (the day itself)
            cell = f"{_column_letters(places[c])}{day_60.arg_true()[0] + 1}"  # its sheet row, from 1
            msg = f"the cell {cell} is Excel's day 60, 1900-02-29, which no calendar has"
            raise ReadError(msg)


def _column_number(letters: bytes) -> int:
    """Return the column *letters* name, 1-based (``A`` is 1, ``AA`` 27), as calamine reads them, in either case."""
    number = 0
    for letter in letters.upper():
        number = number * 26 + letter - ord("A") + 1
    return number


@contextlib.contextmanager
def _unzipped(body: bytes) -> Generator[zipfile.ZipFile]:
    """Open an ``.xlsx`` *body*'s zip, raising ReadError for one that won't open, lists a name twice or won't inflate.

    A name listed twice is refused as :mod:`flatread.archives` refuses it: zipfile reads its member once per listing.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            _listed_once(archive)
            yield archive
    except ReadError:  # a ValueError, as zipfile's own errors are
        raise
    except _UNZIP_ERRORS as e:
        msg = f"the body is a workbook's zip that will not open: {e}"
        raise CorruptArchiveError(msg) from e


def _xlsx_sheets(body: bytes) -> dict[str, list[str]]:
    """Return the members of an ``.xlsx`` *body* that hold each sheet its workbook lists, by the sheet's name.

    A sheet is found as calamine finds it: its ``r:id`` in ``xl/workbook.xml``, that relationship's ``Target`` in
    ``xl/_rels/workbook.xml.rels`` (under ``xl/``, or from the root where it opens with ``/``), in any case, its
    entities read or not. A zip that will not open, or that holds no ``xl/workbook.xml`` and its rels (an ``.xlsb``, an
    ``.ods``), raises ReadError.
    """
    with _unzipped(body) as archive:
        names = {name.lower(): name for name in archive.namelist()}
        book, links = names.get("xl/workbook.xml"), names.get("xl/_rels/workbook.xml.rels")
        if book is None or links is None:
            # calamine also reads an .xlsb and an .ods from a zip, whose sheets this bounds not: neither is read
            msg = "the body is a zip but no .xlsx workbook (an .xlsb or .ods is not read): it has no xl/workbook.xml"
            raise UnknownLayoutError(msg)
        ids: dict[bytes, str] = {}
        for tag in _SHEET_TAG.finditer(_inflated(archive, book)):
            attributes = _attributes(tag[1])
            sheet = next((value for name, value in attributes if name == b"name"), b"")
            ids.update(
                (value, html.unescape(sheet.decode("utf-8", "replace")))
                for name, value in attributes
                if name.rpartition(b":")[2] == b"id"
            )
        sheets: dict[str, list[str]] = {}
        for tag in _RELATIONSHIP_TAG.finditer(_inflated(archive, links)):
            attributes = dict(_attributes(tag[1]))
            if (sheet := ids.get(attributes.get(b"Id", b""))) is not None and (
                target := attributes.get(b"Target")
            ) is not None:
                written = target.decode("utf-8", "replace")
                paths = {
                    path[1:] if path.startswith("/") else f"xl/{path}" for path in {written, html.unescape(written)}
                }
                sheets.setdefault(sheet, []).extend(names[path.lower()] for path in paths if path.lower() in names)
    return sheets


def _check_xlsx_span(body: bytes, parts: Collection[str], kept: dict[str, list[str]]) -> set[str]:
    """Refuse an ``.xlsx`` *body* one of whose sheet *parts* spans past :data:`_SPAN_MAX` cells or its columns.

    A sheet's span runs from A1 to its last cell's row and column: a cell's own reference, or, written without one, its
    place (the next column in its row, its row's ``r`` or the row after the last). A part whose every cell opens on a
    short reference is bounded by one pass of polars' regex engine (:data:`_QUICK_SPANS`, about 1 ms a MB with its
    inflating); one with longer references has them read; one written otherwise is read tag by tag. A part in another
    encoding than UTF-8 calamine refuses to load. Return the parts each of whose cells opens on its own reference; a
    part of one chunk (:data:`_CHUNK`) is inflated once, and its text *kept* for a later scan, by its name.
    """
    referenced = set()
    with _unzipped(body) as archive:
        for part in parts:
            if archive.getinfo(part).file_size <= _CHUNK:
                kept[part] = [archive.read(part).decode("utf-8", "replace")]
            rows, columns, placed = _xlsx_span(archive, part, kept.get(part))
            _refuse_span(rows, columns)
            if not placed:
                referenced.add(part)
    return referenced


def _attributes(tag: bytes) -> list[tuple[bytes, bytes]]:
    """Return the attributes in a tag's *tag* text, in order: each name and value, as written (no entity read)."""
    return [(match[1], match[2] if match[2] is not None else match[3]) for match in _ATTRIBUTE.finditer(tag)]


def _xlsx_span(archive: zipfile.ZipFile, name: str, text: list[str] | None) -> tuple[int, int, bool]:
    """Return the rows and columns sheet part *name*, or its *text* where kept, spans, from A1 to its last cell.

    And whether its cells were placed tag by tag, there being one that does not open on its own reference.

    Where every ``<c>`` opens on its reference alone, each cell is its reference: short ones bound the span at once
    (:data:`_QUICK_SPANS`), and any other is found from the references. Any other part is placed tag by tag
    (:func:`_placed_span`).
    """
    for unplaced, (rows, columns) in _QUICK_SPANS:
        if not _found(_texts(archive, name, text), unplaced):
            return rows, columns, False
    if _found(_texts(archive, name, text), _UNREFERENCED):
        return *_placed_span(archive, name), True
    rows = columns = 0
    for chunk in _texts(archive, name, text):
        parts = pl.Series([chunk]).str.extract_all(_REFERENCE).explode().str.extract_groups(_REFERENCE)
        # The largest of each, as text: a longer number (its leading zeros dropped), or name, is the larger.
        widest = (
            parts.struct.field("2").str.strip_chars_start("0").str.pad_start(24, "0").max(),
            parts.struct.field("1").str.to_uppercase().str.pad_start(24, "@").max(),
        )
        rows = max(rows, int(str(widest[0] or 0)))
        columns = max(columns, _column_number(str(widest[1] or "").lstrip("@").encode()))
    return rows, columns, False


def _found(texts: Iterable[str], pattern: str) -> bool:
    """Return whether regex *pattern* is found in a part's *texts*, chunk by chunk, its first find ending the scan."""
    return any(pl.Series([text]).str.contains(pattern).item() for text in texts)


def _texts(archive: zipfile.ZipFile, name: str, text: list[str] | None) -> Iterator[str]:
    """Yield sheet part *name*'s text, *text* where kept, else inflated chunk by chunk (:func:`_chunks`)."""
    if text is not None:
        yield from text
        return
    with archive.open(name) as part:
        for chunk in _chunks(part):
            yield chunk.decode("utf-8", "replace")


def _chunks(part: typing.IO[bytes]) -> Iterator[bytes]:
    """Yield *part* inflated, each chunk ending before the last ``<`` it holds, so that no tag spans two."""
    rest = b""
    while chunk := part.read(_CHUNK):
        chunk = rest + chunk
        cut = max(chunk.rfind(b"<"), 0)  # no "<" past the first: the chunk waits for the next
        if cut:
            yield chunk[:cut]
        rest = chunk[cut:]
    yield rest


def _placed_span(archive: zipfile.ZipFile, name: str) -> tuple[int, int]:
    """Return sheet part *name*'s span, each ``<row>`` and ``<c>`` placed as calamine places it, the last ``r`` winning.

    A row is its ``r``, or the one after the last; a cell is its reference, or the next column in its row; a prefixed
    attribute (``x:r``) places nothing, and a reference calamine cannot read raises in its load.
    """
    rows = columns = row = column = 0
    with archive.open(name) as part:
        for chunk in _chunks(part):
            for tag in _PLACING_TAG.finditer(chunk):
                place = [value for key, value in _attributes(tag[2]) if key == b"r"]
                if tag[1] == b"row":
                    row = int(place[-1]) if place and place[-1].isdigit() else row + 1
                    column = 0
                    rows = max(rows, row)
                    continue
                reference = _CELL_REFERENCE.fullmatch(place[-1]) if place else None
                if reference is None:
                    column += 1
                    rows = max(rows, row)
                else:
                    column = _column_number(reference[1])
                    rows = max(rows, int(reference[2]))
                columns = max(columns, column)
    return rows, columns


def _workbook(body: bytes) -> fastexcel.ExcelReader:
    """Return the workbook *body*, open, or raise ReadError for a body that is no workbook or spans too far.

    A sheet calamine would build past :data:`_SPAN_MAX` cells is refused before it is built: calamine builds an Excel
    97 or 95 workbook's every sheet as it opens it, so each is bounded first, by its BIFF records (about 0.3 µs each, a
    quarter of a second for a million cells); an ``.xlsx``'s sheet as it is first loaded (:class:`_BoundedXlsx`), since
    a read loads one sheet or a few of the workbook's dozens. A body that is neither is fastexcel's to read or refuse.
    """
    if body.startswith(_COMPOUND):
        _check_xls_span(body)
    sheets = _xlsx_sheets(body) if body.startswith(b"PK") else None
    with _loading("the body is not a workbook"):
        opened = fastexcel.read_excel(body)
    return opened if sheets is None else _BoundedXlsx(opened, body, sheets)


class _BoundedXlsx(fastexcel.ExcelReader):
    """An ``.xlsx`` open in fastexcel, each sheet bounded (:func:`_check_xlsx_span`) before it is first loaded."""

    def __init__(self, opened: fastexcel.ExcelReader, body: bytes, sheets: dict[str, list[str]]) -> None:
        super().__init__(opened._reader)  # noqa: SLF001 - fastexcel's open workbook, as read_excel wraps it
        self._body = body
        self._parts = sheets
        # This open's own: the parts not yet bounded, and those bounded whose every cell opens on its reference.
        self._unbounded = {part for parts in sheets.values() for part in parts}
        self._referenced: set[str] = set()
        self._kept: dict[str, list[str]] = {}  # a small part's text, inflated once for its scans

    @typing.override
    def load_sheet(self, idx_or_name: int | str, **options: typing.Any) -> typing.Any:
        self.bound(idx_or_name)
        return super().load_sheet(idx_or_name, **options)

    def bound(self, idx_or_name: int | str) -> None:
        """Bound the sheet *idx_or_name* (:func:`_check_xlsx_span`), unless it is already: what a load does first."""
        if isinstance(idx_or_name, str) and idx_or_name in self._parts:
            parts = self._parts[idx_or_name]
        else:  # a sheet by its index, or by a name the workbook lists not as written: bound every one
            parts = [part for listed in self._parts.values() for part in listed]
        if unbounded := [part for part in parts if part in self._unbounded]:
            self._referenced |= _check_xlsx_span(self._body, unbounded, self._kept)
            self._unbounded.difference_update(unbounded)

    def forget(self) -> None:
        """Drop the text kept for the sheets bounded so far: a read sheet by sheet keeps one sheet's at a time."""
        self._kept.clear()

    def unnumbered(self, sheet: str, columns: Collection[int]) -> pl.DataFrame | None:
        """Return the cells of *columns* (``A`` is 0) on loaded *sheet* that are no number cells, as its part writes.

        A cell is a number cell but where its ``t`` attribute names another kind (``s``, ``inlineStr`` and ``str``
        text, ``b``, ``e``, ``d``); found by one pass of polars' regex engine, each as its column (``"at"``) and its
        row (``"row"``, from 1). ``None`` where its cells are not each placed by their own reference, as the scan of
        its span found (:func:`_xlsx_span`): only a load tells them then.
        """
        parts = self._parts.get(sheet, [])
        if len(parts) != 1 or parts[0] not in self._referenced:
            return None
        letters = {_column_letters(at): at for at in columns}
        unnumbered = (
            rf'[:<]c r="((?i:{"|".join(letters)}))([0-9]+)"'
            r"""(?:(?:[^>"']|"[^"]*"|'[^']*')*["'\s])?t\s*=\s*["'](?:[^n"']|n[^"']|["'])"""
        )
        found = []
        cells = pl.col("part").str.extract_all(unnumbered).explode().drop_nulls().str.extract_groups(unnumbered)
        with _unzipped(self._body) as archive:
            found.extend(
                pl.DataFrame({"part": [text]}).select(cells)
                for text in _texts(archive, parts[0], self._kept.get(parts[0]))
            )
        return pl.concat(found).select(
            pl.col("part")
            .struct.field("1")
            .str.to_uppercase()
            .replace_strict(letters, return_dtype=pl.Int64)
            .alias("at"),
            pl.col("part").struct.field("2").cast(pl.Int64).alias("row"),
        )


#: The BOF record opening a BIFF3 and a BIFF4 worksheet (Excel 3 and 4), which calamine cannot open.
_BIFF_BOFS: Final = (0x0209, 0x0409)


def _biff_book(body: bytes) -> typing.Any:  # noqa: ANN401 (xlrd's Book, which xlrd does not type)
    """Return the BIFF3 or BIFF4 workbook *body*, open; raise ReadError for one that is neither or xlrd cannot read."""
    if int.from_bytes(body[:2], "little") not in _BIFF_BOFS:
        msg = f"the body is not a BIFF3 or BIFF4 workbook: it opens {body[:4]!r}"
        raise UnknownLayoutError(msg)
    try:
        # A workbook with no CODEPAGE record reads its text as latin-1, as Excel did; xlrd's note of it is dropped.
        return xlrd.open_workbook(file_contents=body, logfile=io.StringIO())
    # xlrd's checks of a corrupt record are its own error, struct's, a lookup's, a decode's or an assert.
    except (xlrd.XLRDError, struct.error, LookupError, ValueError, AssertionError) as e:
        msg = f"the body is not a readable BIFF3 or BIFF4 workbook: {e!r}"
        raise ReadError(msg) from e


def _biff_text(datemode: int, kind: int, value: object, row: int, at: int) -> str | None:
    """Return the text of an xlrd cell of *kind* holding *value*, as fastexcel writes it; an empty cell none.

    A date's serial counts from the workbook's *datemode* (0: 1900, 1: 1904). The cell is at *row* and column *at*
    (0-based), which a ReadError names: a date no calendar has (past year 9999, not a number, Excel's 1900-02-29) or an
    error code none of Excel's.
    """
    match kind, value:
        case xlrd.XL_CELL_TEXT, str():
            return value
        case xlrd.XL_CELL_NUMBER, float():
            return str(int(value)) if value.is_integer() else repr(value)
        case xlrd.XL_CELL_DATE, float():
            # Serial 60 is 1900-02-29 in the 1900 system, which xlrd reads as serial 59's day, as fastexcel does.
            if not datemode and 60 <= value < 61:  # noqa: PLR2004
                msg = f"the cell {xlrd.cellname(row, at)} is Excel's day 60, 1900-02-29, which no calendar has"
                raise ReadError(msg)
            try:
                return f"{xlrd.xldate_as_datetime(value, datemode):%Y-%m-%d %H:%M:%S}"
            except (OverflowError, ValueError) as e:
                msg = f"the cell {xlrd.cellname(row, at)} is a date cell of no date: its serial is {value!r}"
                raise ReadError(msg) from e
        case xlrd.XL_CELL_BOOLEAN, int():
            return _BOOLEAN_CELLS[not value]
        case xlrd.XL_CELL_ERROR, int():
            if (error := xlrd.error_text_from_code.get(value)) is None:
                msg = f"the cell {xlrd.cellname(row, at)} is an error cell of a code none of Excel's: {value:#x}"
                raise ReadError(msg)
            return error
        case _:
            return None
