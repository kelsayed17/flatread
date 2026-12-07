"""A workbook opened safely and its sheets read, each in one parse of the native core; BIFF3 and BIFF4 through xlrd.

An ``.xlsx`` and an ``.xls`` (BIFF5 and BIFF8) are read by calamine, in Rust (``rust/sheet.rs``): each cell's kind, text
and value at once. An ``.xlsx`` sheet is bounded as it is read, cell by cell. An ``.xls`` is bounded before it opens, by
its BIFF records, in the native core (``rust/xls.rs``): calamine's ``Xls`` builds every sheet's dense range as it opens
the workbook (``parse_workbook``, ``Range::from_sparse``, with no limit), so the bound reads the very stream and records
calamine reads, its compound document read as calamine's ``cfb`` module reads it. xlrd's reader finds its stream
otherwise, case-insensitively and through the directory's tree: of a document holding a ``Book`` and a ``WORKBOOK``, it
bounded the ``WORKBOOK``, where calamine builds the ``Book``. The Python reading the native core ports is the tests'
oracle (``tests/support/xls_bound.py``). Neither needs an extra: xlrd, the ``excel`` extra, is imported only where a
BIFF3 or BIFF4 workbook is read (:func:`_biff_book`, :func:`_biff_text`).
"""

import contextlib
import io
import struct
import typing
import zipfile
from collections.abc import Collection, Generator
from typing import Final

import polars as pl

from flatread import _native
from flatread._model import _KIND
from flatread._zip import _INFLATED_MAX, _UNZIP_ERRORS, _inflated, _listed_once
from flatread.errors import CorruptArchiveError, EmptyBodyError, ReadError, UnknownLayoutError

#: A boolean cell as the native reader writes it as text.
_BOOLEAN_CELLS: Final = ("true", "false")


#: Each kind at its place in :data:`flatread._model._KIND`, the place the native core writes a cell's kind as.
_KINDS: Final = pl.Series(_KIND.categories, dtype=_KIND)


#: The bound below which a number cell's whole number is the one written: a cell is a double, so ``9007199254740993``
#: (2**53 + 1) written in its XML reads as 2**53. One at the bound or past it in an ``int`` field is refused, not read
#: as some other number.
_EXACT_INT: Final = 2.0**53


def _whole(numbers: pl.Series) -> pl.Series:
    """Return whether each of *numbers*, floats, is a whole number an ``int`` field reads exactly: below 2**53."""
    return (numbers == numbers.floor()) & (numbers.abs() < _EXACT_INT)


#: The most cells a sheet may span, its rows by its columns, and the most columns, as ``rust/sheet.rs`` holds an
#: ``.xlsx`` sheet's cells to: calamine builds an ``.xls`` sheet's whole span as one dense grid as it opens the
#: workbook, about 33 bytes a cell and more a column (a 200 KB ``.xls`` with one cell moved to row 65,536 and column 256
#: took 860 MB), so a span past them, a DIMENSIONS record declaring one, or an ``.xls``'s sheets spanning past
#: :data:`_SPAN_MAX` cells in all, is refused before it opens. 2^23 cells is 1,048,576 rows by 8 columns, 4,000 times
#: the largest real sheet among the tests' (2,006 cells); 16,384 columns is Excel's own limit.
_SPAN_MAX: Final = 2**23
_COLUMNS_MAX: Final = 16_384


#: An Excel 97 or 95 workbook's opening, a compound document's: bounded before calamine opens it, in the native core
#: (``rust/xls.rs``).
_COMPOUND: Final = bytes.fromhex("d0cf11e0a1b11ae1")


@contextlib.contextmanager
def _unzipped(body: bytes) -> Generator[zipfile.ZipFile]:
    """Open an ``.xlsx`` *body*'s zip, raising ReadError for one that won't open, lists a name twice or won't inflate.

    A name listed twice is refused, as in any zip (:func:`flatread._zip._listed_once`): zipfile reads it each time.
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


def _check_xlsx(body: bytes) -> None:
    """Refuse an ``.xlsx`` *body* that is no workbook's zip, raising ReadError.

    That is a zip that will not open, or lists a name twice (:func:`_unzipped`), or holds no ``xl/workbook.xml`` and its
    rels (an ``.xlsb``, an ``.ods``), or whose workbook part or rels inflate past the cap or fail their CRC-32
    (:func:`flatread._zip._inflated`). What calamine reads of it is bounded as it opens it (:func:`_workbook`).
    """
    with _unzipped(body) as archive:
        names = {name.lower(): name for name in archive.namelist()}
        book, links = names.get("xl/workbook.xml"), names.get("xl/_rels/workbook.xml.rels")
        if book is None or links is None:
            # calamine also reads an .xlsb and an .ods from a zip: neither is read
            msg = "the body is a zip but no .xlsx workbook (an .xlsb or .ods is not read): it has no xl/workbook.xml"
            raise UnknownLayoutError(msg)
        _inflated(archive, book)
        _inflated(archive, links)


def _workbook(body: bytes) -> _native.Workbook:
    """Return the workbook *body*, open, or raise ReadError for a body that is no workbook or spans too far.

    An Excel 97 or 95 workbook's sheets are bounded first, by their BIFF records, in the native core (``rust/xls.rs``),
    since calamine builds every sheet as it opens the workbook: each sheet's span and DIMENSIONS to :data:`_SPAN_MAX`
    cells and :data:`_COLUMNS_MAX` columns, and its sheets to :data:`_SPAN_MAX` cells in all. An ``.xlsx`` is a zip,
    checked first (:func:`_check_xlsx`), whose sheets are each bounded as they are read; and each part calamine reads
    of it, as it opens it and as it reads a sheet, is held to :data:`flatread._zip._INFLATED_MAX` bytes, the size its
    zip declares, to which zip 9 holds calamine's read of it, and its shared strings to :data:`_SPAN_MAX`, as their part
    counts them and as it holds them, in the native core (``rust/xlsx.rs``): calamine reserves room for the count, 24
    bytes a string, unchecked (a 2 KB body counting 4 billion had it reserve 96 GB), and builds each string it holds,
    counted as they inflate where the part's declared size could hold more. A body that is neither is calamine's to
    read or refuse; an empty one, or one of whitespace alone, raises EmptyBodyError, as every format's does.
    """
    if not body.strip():
        msg = "the body is empty"
        raise EmptyBodyError(msg)
    if body.startswith(_COMPOUND) and (refused := _native.check_xls(body, _SPAN_MAX, _COLUMNS_MAX)) is not None:
        raise ReadError(refused)
    if body.startswith(b"PK"):
        _check_xlsx(body)
    try:
        return _native.Workbook(body, _SPAN_MAX, _INFLATED_MAX)
    except _native.SheetError as e:
        message, row = e.args
        raise ReadError(message, row=row) from e
    except ValueError as e:
        msg = f"the body is not a workbook: {e}"
        raise ReadError(msg) from e


def _sheet(
    workbook: _native.Workbook, name: str, null_values: Collection[str]
) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.Series, int]:
    """Return the sheet *name* of *workbook*, read: its four frames, its rows' raw text, and its first column's place.

    The frames are its text, kinds, floats and moments, each of the columns ``0``, ``1``, ..., the sheet's from its
    first column holding a cell (its place, ``A`` 0) to its last, and of its rows from row 1 to the last holding one;
    the kinds an Enum, a byte a cell, which the native core writes as each kind's place among them. A row's raw text is
    its cells holding a kind, joined by tabs to the last. The native core writes the grid's cells as one column of the
    sheet's columns one after another, which each frame's columns are slices of: an Arrow column of its own costs a
    column a kilobyte or more.

    An error cell a word of *null_values* names holds nothing; any other, a date cell on Excel's day 60 or of no date,
    a span past :data:`_SPAN_MAX` cells or :data:`_COLUMNS_MAX` columns, or whose rows, each column counted as what a
    read spends on it, pass the cells a CSV body of the workbook's bytes splits into (``_native.SHEET_COLUMN_CELLS``,
    ``CELLS_A_BYTE``, ``FEWEST_CELLS``), a cell past Excel's last row or column (``XFD1048576``), the sheets read of
    *workbook* spanning past :data:`_SPAN_MAX` cells in all (a workbook read sheet by sheet), and a cell whose text
    takes theirs past ``_native.TEXT_A_BYTE`` bytes a byte of the workbook (``FEWEST_TEXT`` for less), each cell's
    counted twice, raise ReadError, as does a sheet calamine will not load.
    """
    try:
        cells, raw, first, width = workbook.read(name, sorted(null_values), _SPAN_MAX, _COLUMNS_MAX)
    except _native.SheetError as e:
        message, row = e.args
        raise ReadError(message, row=row) from e
    except ValueError as e:
        msg = f"the workbook's {name!r} sheet will not load: {e}"
        raise ReadError(msg) from e
    grid, raw = pl.DataFrame(cells), pl.DataFrame(raw).to_series()
    rows = raw.len()
    text, kinds, floats, moments = (
        pl.DataFrame([column.slice(at * rows, rows).alias(str(at)) for at in range(width)])
        for column in (grid["text"], _KINDS.gather(grid["kind"]), grid["float"], grid["moment"])
    )
    return text, kinds, floats, moments, raw, first


#: The BOF record opening a BIFF3 and a BIFF4 worksheet (Excel 3 and 4), which calamine cannot open, and its version.
_BIFF_BOFS: Final = {0x0209: "BIFF3", 0x0409: "BIFF4"}


def _biff_book(body: bytes) -> typing.Any:  # noqa: ANN401 (xlrd's Book, which xlrd does not type)
    """Return the BIFF3 or BIFF4 workbook *body* (opening on its BOF record), open; raise ReadError if xlrd cannot."""
    import xlrd  # noqa: PLC0415 (the excel extra, for BIFF3 and BIFF4 alone)

    try:
        # A workbook with no CODEPAGE record reads its text as latin-1, as Excel did; xlrd's note of it is dropped.
        return xlrd.open_workbook(file_contents=body, logfile=io.StringIO())
    # xlrd's checks of a corrupt record are its own error, struct's, a lookup's, a decode's or an assert.
    except (xlrd.XLRDError, struct.error, LookupError, ValueError, AssertionError) as e:
        msg = f"the body is not a readable BIFF3 or BIFF4 workbook: {e!r}"
        raise ReadError(msg) from e


def _biff_text(  # noqa: PLR0913 (a cell, its place, and the reader's words for none)
    datemode: int, kind: int, value: object, row: int, at: int, *, nulls: Collection[str] = ()
) -> str | None:
    """Return the text of an xlrd cell of *kind* holding *value*; an empty cell none.

    A date's serial counts from the workbook's *datemode* (0: 1900, 1: 1904). The cell is at *row* and column *at*
    (0-based), which a ReadError names: a date no calendar has (past year 9999, not a number, Excel's 1900-02-29), an
    error code none of Excel's, or an error cell (``#N/A``), which holds no value, unless one of *nulls*, the reader's
    words for none, is its text: it then holds none, as the native core reads an error cell (``rust/sheet.rs``).
    """
    import xlrd  # noqa: PLC0415 (the excel extra, for BIFF3 and BIFF4 alone)

    match kind, value:
        case xlrd.XL_CELL_TEXT, str():
            return value
        case xlrd.XL_CELL_NUMBER, float():
            return str(int(value)) if value.is_integer() else repr(value)
        case xlrd.XL_CELL_DATE, float():
            # Serial 60 is 1900-02-29 in the 1900 system, which xlrd reads as serial 59's day, as calamine does.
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
            if error in nulls:
                return None
            msg = (
                f"the cell {xlrd.cellname(row, at)} holds the error {error}, which is no value (a reader whose"
                f" null_values names it reads it as none): row {row + 1}"
            )
            raise ReadError(msg, row=row + 1)
        case _:
            return None
