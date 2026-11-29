"""A workbook opened safely and its sheets read, each in one parse of the native core; BIFF3 and BIFF4 through xlrd.

An ``.xlsx`` and an ``.xls`` (BIFF5 and BIFF8) are read by calamine, in Rust (``rust/sheet.rs``): each cell's kind, text
and value at once. An ``.xlsx`` sheet is bounded as it is read, cell by cell. An ``.xls`` is bounded before it opens, by
its BIFF records (:func:`_check_xls_span`): calamine's ``Xls`` builds every sheet's dense range as it opens the workbook
(``parse_workbook``, ``Range::from_sparse``, with no limit), so the bound reads the very stream and records calamine
reads, its compound document read as calamine's ``cfb`` module reads it (:class:`_Compound`). xlrd's reader finds its
stream otherwise, case-insensitively and through the directory's tree: of a document holding a ``Book`` and a
``WORKBOOK``, it bounded the ``WORKBOOK``, where calamine builds the ``Book``. Neither needs an extra: xlrd, the
``excel`` extra, is imported only where a BIFF3 or BIFF4 workbook is read (:func:`_biff_book`, :func:`_biff_text`).
"""

import contextlib
import io
import itertools
import struct
import typing
import zipfile
from collections.abc import Collection, Generator
from typing import Final

import polars as pl

from flatread import _native
from flatread._zip import _INFLATED_MAX, _UNZIP_ERRORS, _inflated, _listed_once
from flatread.errors import CorruptArchiveError, ReadError, UnknownLayoutError

#: A boolean cell as the native reader writes it as text.
_BOOLEAN_CELLS: Final = ("true", "false")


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


#: An Excel 97 or 95 workbook's opening, a compound document's. The BIFF records calamine reads as it opens one: the
#: globals' BOUNDSHEETs, each placing a sheet in the stream, to their EOF; then each sheet from its place to its EOF,
#: its DIMENSIONS, by which calamine reserves room for its cells, and its cells (a BLANK or MULBLANK it does not read),
#: each record opening with its row and column, a MULRK a run of them; a STRING, a formula's text, is a cell at the
#: place of the FORMULA before it, A1 before any.
_COMPOUND: Final = bytes.fromhex("d0cf11e0a1b11ae1")
_BOUNDSHEET: Final = 0x0085
_EOF: Final = 0x000A
_DIMENSIONS: Final = 0x0200
_FORMULA: Final = 0x0006
_MULRK: Final = 0x00BD
_STRING: Final = 0x0207
_BIFF_CELLS: Final = frozenset({_FORMULA, _MULRK, 0x00D6, 0x00FD, 0x0203, 0x0204, 0x0205, 0x027E})
#: A record's kind and size, then its data's first two words: a cell's row and column, a BOUNDSHEET's place.
_HEAD: Final = struct.Struct("<HHHH")
#: The last first column of a DIMENSIONS record calamine keeps (MS-XLS's ColU): one past it is read as column 0.
_COLUMN_U: Final = 0xFF


def _refuse_span(rows: int, columns: int, *, spans: str = "spans") -> None:
    """Raise ReadError for a sheet of *rows* by *columns*, past :data:`_SPAN_MAX` cells or :data:`_COLUMNS_MAX`."""
    if rows > 0 and (columns > _COLUMNS_MAX or rows * columns > _SPAN_MAX):  # a sheet of no cell spans none
        msg = (
            f"a sheet of the workbook {spans} {rows} rows by {columns} columns, past the {_SPAN_MAX} cells and"
            f" {_COLUMNS_MAX} columns a sheet is read to"
        )
        raise ReadError(msg)


#: A compound document's header, its first 512 bytes; the sector ids that end a chain, mark a DIFAT sector, and begin
#: those no chain passes through; a mini sector's size, and the size of a stream under which it is in the mini stream.
_HEADER: Final = 512
_END_OF_CHAIN: Final = 0xFFFF_FFFE
_DIFAT_SECTOR: Final = 0xFFFF_FFFC
_RESERVED: Final = 0xFFFF_FFFA
_MINI_SECTOR: Final = 64
_MINI_CUTOFF: Final = 4096
#: The most DIFAT ids calamine may reserve room for as it opens a document, 4 bytes each: it reads their count from the
#: header's 32 bits at offset 62, half the mini FAT's first sector and half its count, unchecked. 2^23 is a mini FAT
#: of under 128 sectors, a mini stream under 1 MiB.
_DIFAT_IDS_MAX: Final = 2**23
#: The streams calamine reads a workbook from, the first of them the document holds, in turn: an Excel 97's, a 95's.
_WORKBOOK_STREAMS: Final = ("Workbook", "Book", "WORKBOOK", "BOOK")


def _words(chunk: bytes | memoryview) -> list[int]:
    """Return *chunk*'s whole little-endian 32-bit words, as calamine reads a sector's ids."""
    return list(struct.unpack_from(f"<{len(chunk) // 4}I", chunk))


class _Compound:
    """A compound document's sectors and directory, read as calamine reads them (its ``cfb`` module).

    Its sectors are of 512 or 4,096 bytes after the header, which fills the first; its FAT is the sectors its DIFAT
    lists, the header's 109 ids and its chain of DIFAT sectors; its directory is a chain, of 128-byte entries, the
    first the root, whose stream is the mini stream. A document calamine cannot read raises ReadError, as does a chain
    that loops, which calamine follows without end.
    """

    def __init__(self, body: bytes) -> None:
        shift, mini_shift = struct.unpack_from("<HH", body, 30) if len(body) >= _HEADER else (0, 0)
        if shift not in {9, 12} or mini_shift != 6:  # noqa: PLR2004 (sectors of 512 or 4,096 bytes, mini ones of 64)
            _not_compound(f"its {len(body)} bytes are no compound document of sectors of 512 or 4,096 bytes")
        self.size = 1 << shift
        if len(body) < self.size:
            _not_compound("its header is cut")
        self.data, self.last = memoryview(body)[self.size :], len(body) // self.size
        # calamine reserves room for as many FAT ids as the header counts FAT sectors, and for DIFAT ids by the count it
        # reads at offset 62, each unchecked: on a host that does not overcommit, a failed reservation aborts.
        fats, difat_ids = struct.unpack_from("<I", body, 44)[0], struct.unpack_from("<I", body, 62)[0]
        if fats > self.last:
            _not_compound(f"its header counts {fats} FAT sectors, more than the {self.last} sectors it holds")
        if difat_ids > _DIFAT_IDS_MAX:
            _not_compound(f"its header has calamine reserve {difat_ids} DIFAT ids, past {_DIFAT_IDS_MAX}")
        difat, sid, seen = _words(body[76:_HEADER]), struct.unpack_from("<I", body, 68)[0], set()
        while sid < _RESERVED:  # each DIFAT sector's last word is the next one's
            if sid in seen:
                _not_compound(f"its DIFAT loops at sector {sid}")
            seen.add(sid)
            difat += _words(self.sector(sid))
            sid = difat.pop()
        self.fat = [word for sid in difat if sid < _DIFAT_SECTOR for word in _words(self.sector(sid))]
        directory = self.chain(struct.unpack_from("<I", body, 48)[0], self.fat)
        if not directory or len(directory) % 128:
            _not_compound("its directory is no whole entries")
        entries = [directory[at : at + 128] for at in range(0, len(directory), 128)]
        self.names = [entry[:64].decode("utf-16-le", "replace").partition("\x00")[0] for entry in entries]
        self.starts = [struct.unpack_from("<I", entry, 116)[0] for entry in entries]
        # A stream's length: 32 bits beside sectors of 512 bytes, 64 beside sectors of 4,096.
        wide = "<I" if self.size == _HEADER else "<Q"
        self.lengths = [struct.unpack_from(wide, entry, 120)[0] for entry in entries]
        if struct.unpack_from("<H", body, 26)[0] != 3 and self.starts[0] == _END_OF_CHAIN:  # noqa: PLR2004 (version 3)
            _not_compound("its root directory is empty")
        # The mini stream, the root's, and the mini FAT, which calamine reads as it opens a document listing a mini FAT.
        first, count = struct.unpack_from("<II", body, 60)
        self.mini = memoryview(self.chain(self.starts[0], self.fat, self.lengths[0]) if count else b"")
        self.mini_fat = _words(self.chain(first, self.fat, count * self.size)) if count else None

    def sector(self, sid: int, sectors: memoryview | None = None, bound: int = 0, width: int = 0) -> memoryview:
        """Return the sector *sid* of *sectors* (the document's own, by default), of *width* bytes, *bound* the last."""
        sectors, bound, width = (self.data, self.last, self.size) if sectors is None else (sectors, bound, width)
        if sid > bound or sid * width > len(sectors):
            _not_compound(f"its sector {sid} is past its end")
        return sectors[sid * width : sid * width + width]

    def chain(self, start: int, table: list[int], length: int | None = None, **mini: typing.Any) -> bytes:  # noqa: ANN401
        """Return the chain of sectors from *start* through *table*, cut at *length*: the mini stream's, by *mini*."""
        out, seen, sid = bytearray(), set(), start
        while sid != _END_OF_CHAIN:
            if sid in seen:
                _not_compound(f"its chain of sectors loops at sector {sid}")
            seen.add(sid)
            out += self.sector(sid, **mini)
            if length is not None and len(out) >= length:
                break
            if sid >= len(table):
                _not_compound(f"its sector {sid} is past its allocation table")
            sid = table[sid]
        return bytes(out if length is None else out[:length])

    def workbook(self) -> bytes | None:
        """Return the workbook stream calamine reads, the first of :data:`_WORKBOOK_STREAMS` held, or ``None``."""
        found = next((self.names.index(name) for name in _WORKBOOK_STREAMS if name in self.names), None)
        if found is None:
            return None
        if self.lengths[found] >= _MINI_CUTOFF:
            return self.chain(self.starts[found], self.fat, self.lengths[found])
        if self.mini_fat is None:
            _not_compound("its workbook stream lies in a mini stream it holds none of")
        # calamine bounds a mini sector by eight a sector, as a 512-byte sector holds.
        within = {"sectors": self.mini, "bound": self.last * 8, "width": _MINI_SECTOR}
        return self.chain(self.starts[found], self.mini_fat, self.lengths[found], **within)


def _not_compound(why: str) -> typing.NoReturn:
    msg = f"the body is not a readable Excel workbook: {why}"
    raise ReadError(msg)


def _check_xls_span(body: bytes) -> None:
    """Refuse an Excel 97 or 95 workbook *body* whose sheets calamine would build, or reserve room for, past the caps.

    calamine builds each sheet's span, from its first filled cell to its last (a BLANK cell is none), as one dense grid
    as it opens the workbook, having reserved room for the cells its DIMENSIONS record declares: a span or a declared
    one past :data:`_SPAN_MAX` cells or :data:`_COLUMNS_MAX` columns is refused, as are sheets spanning past
    :data:`_SPAN_MAX` cells in all. The records are those calamine reads: of the workbook stream it reads
    (:class:`_Compound`), the globals to their EOF, then each sheet from the place its BOUNDSHEET record gives to its
    own EOF; a record cut short ends them, as it ends calamine's read with an error. Sheets whose records overlap each
    other's or the globals', which calamine would read twice, are refused.
    """
    if (stream := _Compound(body).workbook()) is None:  # no workbook in it, which calamine refuses
        return
    padded, end, at, places = stream + bytes(4), len(stream), 0, []  # padded: a head read at the stream's end
    while at + 4 <= end:
        kind, size, low, high = _HEAD.unpack_from(padded, at)
        if at + 4 + size > end:
            break
        at += 4 + size
        if kind == _BOUNDSHEET and size >= 4:  # noqa: PLR2004 (its place, 32 bits: a shorter one calamine refuses)
            places.append(low | high << 16)
        elif kind == _EOF:
            break
    places.sort()
    total = 0
    for place, stop in itertools.pairwise([*places, end]):
        if place < at:  # at: where the globals end
            _overlap()
        rows, columns = _span(padded, end, place, stop)
        _refuse_span(rows, columns)
        total += max(rows, 0) * max(columns, 0)
    if total > _SPAN_MAX:
        msg = f"the workbook's sheets span {total} cells in all, past the {_SPAN_MAX} cells its sheets are read to"
        raise ReadError(msg)


def _overlap() -> typing.NoReturn:
    msg = "the workbook's sheets overlap each other or its globals: calamine would read their records twice"
    raise ReadError(msg)


def _span(stream: bytes, end: int, place: int, stop: int) -> tuple[int, int]:
    """Return the rows and columns of the grid calamine builds of the sheet at *place* of *stream*'s first *end* bytes.

    A DIMENSIONS record declaring past the caps raises ReadError, as does a record reaching *stop*, where the next part
    of the stream begins. A cell record too short for its row and column, which calamine refuses with its workbook,
    places none.
    """
    unpack, at, formula = _HEAD.unpack_from, place, (0, 0)  # formula: a STRING's place, the FORMULA's before it
    low_row = low_column = 1 << 32
    high_row = high_column = -1
    while at + 4 <= end:
        if at >= stop:
            _overlap()
        kind, size, row, first = unpack(stream, at)
        if at + 4 + size > end:
            break
        data, at = at + 4, at + 4 + size
        if kind in _BIFF_CELLS and size >= 4:  # noqa: PLR2004 (its row and column)
            last = first + _run(stream, data, size) - 1 if kind == _MULRK else first
            if kind == _FORMULA:
                formula = (row, first)
        elif kind == _STRING:
            row, first = formula
            last = first
        elif kind == _DIMENSIONS:
            if (declared := _declared(stream[data:at])) is not None:
                _refuse_span(*declared, spans="declares, in its DIMENSIONS record,")
            continue
        elif kind == _EOF:
            break
        else:
            continue
        low_row, high_row = min(low_row, row), max(high_row, row)
        low_column, high_column = min(low_column, first), max(high_column, last)
    return int(high_row - low_row + 1), int(high_column - low_column + 1)


def _word(data: bytes, at: int, width: int = 2) -> int:
    """Return the little-endian unsigned integer of *width* bytes at *at* of *data*."""
    return int.from_bytes(data[at : at + width], "little")


def _run(stream: bytes, at: int, size: int) -> int:
    """Return how many cells calamine reads of the MULRK record of *size* bytes at *at*: none of one it refuses.

    Its cells are the 6-byte runs between its first column and its last, which calamine checks against the record's
    size in 16-bit arithmetic, so a last column before the first wraps.
    """
    if size < 6:  # noqa: PLR2004 (its row, first column and last)
        return 0
    first, stated = _word(stream, at + 2), _word(stream, at + size - 2)
    return (size - 6) // 6 if size == 6 + 6 * ((stated - first + 1) & 0xFFFF) else 0


def _declared(data: bytes) -> tuple[int, int] | None:
    """Return the rows and columns a DIMENSIONS record's *data* has calamine reserve room for, as it reads them.

    A BIFF8 record's rows are 32 bits, a BIFF5 one's 16; its last row and column are one past the sheet's, and a first
    column past :data:`_COLUMN_U`, or past the last, is read as 0. A last row before the first wraps the rows at 2^32,
    as calamine's subtraction does. ``None`` for a record of another size, which calamine refuses with its workbook.
    """
    match len(data):
        case 10:
            first, last, low, high = _word(data, 0), _word(data, 2), _word(data, 4), _word(data, 6)
        case 14:
            first, last, low, high = _word(data, 0, 4), _word(data, 4, 4), _word(data, 8), _word(data, 10)
        case _:
            return None
    if low > _COLUMN_U or high < low:
        low = 0
    if not last or not high:  # no span declared: calamine reserves one cell
        return 1, 1
    return (last - first) % (1 << 32), high - low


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

    An Excel 97 or 95 workbook's sheets are bounded first, by their BIFF records (about 0.3 µs each, a quarter of a
    second for a million cells), since calamine builds every sheet as it opens the workbook. An ``.xlsx`` is a zip,
    checked first (:func:`_check_xlsx`), whose sheets are each bounded as they are read; and each part calamine reads
    of it, as it opens it and as it reads a sheet, is held to :data:`flatread._zip._INFLATED_MAX` bytes as it inflates,
    whatever size the zip declares (calamine's zip reader inflates a deflated part to its end), and its shared strings
    to :data:`_SPAN_MAX`, as their part counts them and as it holds them, in the native core (``rust/xlsx.rs``):
    calamine reserves room for the count, 24 bytes a string, unchecked (a 2 KB body counting 4 billion had it reserve
    96 GB), and builds each string it holds. The count is held to the cap, not to what the part's size could hold (5
    bytes a string at the least): that size is the zip's word, which calamine's reader does not read. A body that is
    neither is calamine's to read or refuse.
    """
    if body.startswith(_COMPOUND):
        _check_xls_span(body)
    elif body.startswith(b"PK"):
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
) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.DataFrame, int]:
    """Return the sheet *name* of *workbook*, read: its text, kinds, floats and moments, and its first column's place.

    Each is a frame of the columns ``0``, ``1``, ..., the sheet's from its first column holding a cell (its place, ``A``
    0) to its last, and of its rows from row 1 to the last holding one. An error cell a word of *null_values* names
    holds nothing; any other, a date cell on Excel's day 60 or of no date, and a span past :data:`_SPAN_MAX` cells or
    :data:`_COLUMNS_MAX` columns raise ReadError, as does a sheet calamine will not load.
    """
    try:
        text, kinds, floats, moments, first = workbook.read(name, sorted(null_values), _SPAN_MAX, _COLUMNS_MAX)
    except _native.SheetError as e:
        message, row = e.args
        raise ReadError(message, row=row) from e
    except ValueError as e:
        msg = f"the workbook's {name!r} sheet will not load: {e}"
        raise ReadError(msg) from e
    return pl.DataFrame(text), pl.DataFrame(kinds), pl.DataFrame(floats), pl.DataFrame(moments), first


#: The BOF record opening a BIFF3 and a BIFF4 worksheet (Excel 3 and 4), which calamine cannot open.
_BIFF_BOFS: Final = (0x0209, 0x0409)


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
