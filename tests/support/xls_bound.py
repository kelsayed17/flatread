"""The Python reading of an Excel 97 or 95 workbook's bound, kept as the oracle the native core's walk is held to.

``rust/xls.rs`` ports its walk of the workbook stream, word for word: the native core refuses each workbook this
refuses, by the same words, and passes the rest (``tests/test_native.py``, a hypothesis test over the compound
builder's crafted files). It reads the caps from :mod:`flatread._excel` as it runs, as the native core is handed them,
so a test's monkeypatch reaches both. It walks the stream it is handed: the native core reads it from its compound
document by cfb, as calamine does, which no Python reading holds it to. Its shared strings are decoded as Python decodes
them, which is calamine's decoding for the code page of an Excel 97 workbook, 1200, but for a string opening with a
byte order mark or holding a lone surrogate, which the hypothesis test writes none of; another code page is the native
core's alone to decode.
"""

import itertools
import typing
from typing import Final

from flatread import _excel
from flatread.errors import ReadError

#: The BIFF records calamine reads as it opens a workbook: the globals' BOUNDSHEETs, each placing a sheet in the stream,
#: their CODEPAGE and their SST, the shared strings, read on into the CONTINUE records after it, to their EOF; then each
#: sheet from its place to its EOF, its cells (a BLANK or MULBLANK it does not read), each record opening with its row
#: and column, a MULRK a run of them, a LABELSST naming a shared string; a STRING, a formula's text, is a cell at the
#: place of the FORMULA before it, A1 before any; a ShrFmla or an Array, a formula shared by a range's cells. A sheet's
#: BOF past its first opens a substream nested in it (an embedded chart's), whose records, to its own EOF, are none of
#: the sheet's.
_BOF: Final = 0x0809
_BOUNDSHEET: Final = 0x0085
_CODEPAGE: Final = 0x0042
_CONTINUE: Final = 0x003C
_EOF: Final = 0x000A
_FORMULA: Final = 0x0006
_LABELSST: Final = 0x00FD
_MULRK: Final = 0x00BD
_SST: Final = 0x00FC
_STRING: Final = 0x0207
_SHARED: Final = 0x04BC
_ARRAY: Final = 0x0221
_BIFF_CELLS: Final = frozenset({_FORMULA, _MULRK, 0x00D6, 0x0203, 0x0204, 0x0205, 0x027E})
#: The columns past which calamine looks a shared formula's range up for each cell it covers by a scan of them all.
_WIDE: Final = 64
#: The bytes of text a workbook's sheets hold at most for each of its bytes, and however few its bytes.
_TEXT_A_BYTE: Final = 256
_FEWEST_TEXT: Final = 1 << 24
#: An Excel 97 workbook's code page, UTF-16's.
_UTF_16: Final = 1200


def _refuse_span(rows: int, columns: int) -> None:
    """Raise ReadError for a sheet of *rows* by *columns*, past the cells or the columns a sheet is read to."""
    if rows > 0 and (
        columns > _excel._COLUMNS_MAX or rows * columns > _excel._SPAN_MAX
    ):  # a sheet of no cell spans none
        msg = (
            f"a sheet of the workbook spans {rows} rows by {columns} columns, past the {_excel._SPAN_MAX} cells and"
            f" {_excel._COLUMNS_MAX} columns a sheet is read to"
        )
        raise ReadError(msg)


def _word(data: bytes, at: int, width: int = 2) -> int:
    """Return the little-endian unsigned integer of *width* bytes at *at* of *data*, 0 past its end."""
    return int.from_bytes(data[at : at + width], "little") if at + width <= len(data) else 0


def _record(stream: bytes, at: int) -> tuple[int, bytes, list[bytes], int] | None:
    """Return the record at *at* of *stream* as calamine's ``RecordIter`` reads it, or ``None`` past it or cut short.

    That is its kind, its data, the CONTINUE records after it, and where the next record begins.
    """
    kind, size = _word(stream, at), _word(stream, at + 2)
    if at + 4 + size > len(stream):
        return None
    data, after, continues = stream[at + 4 : at + 4 + size], at + 4 + size, list[bytes]()
    while len(stream) > after + 4 and _word(stream, after) == _CONTINUE:
        size = _word(stream, after + 2)
        if after + 4 + size > len(stream):
            return None
        continues.append(stream[after + 4 : after + 4 + size])
        after += 4 + size
    return kind, data, continues, after


def check(stream: bytes, size: int) -> None:
    """Refuse the workbook *stream* of a body of *size* bytes whose sheets calamine would build past the caps.

    calamine builds each sheet's span, from its first filled cell to its last (a BLANK cell is none), as one dense grid
    as it opens the workbook, a shared string copied into each cell naming it and a shared formula decoded for each cell
    it covers: a span past the cells or the columns a sheet is read to is refused, as are sheets spanning past those
    cells in all, and text past 256 bytes a byte of the body (16 MiB for less), a shared string counted twice a cell
    naming it, a shared formula its bytes and the wide ranges calamine scans for it, a cell. The records are those
    calamine reads: the globals to their EOF, then each sheet from the place its BOUNDSHEET record gives to its own EOF;
    a record cut short ends them, as it ends calamine's read with an error. Sheets whose records overlap each other's or
    the globals', which calamine would read twice, are refused.
    """
    at, places, strings = 0, [], []
    while (read := _record(stream, at)) is not None:
        kind, data, continues, at = read
        if kind == _BOUNDSHEET and len(data) >= 4:
            places.append(_word(data, 0, 4))
        elif kind == _CODEPAGE and (len(data) < 2 or _word(data, 0) != _UTF_16):
            return  # another code page is the native core's alone to decode
        elif kind == _SST:
            if (shared := _strings(data, continues)) is None:
                return  # calamine fails on it before it builds a sheet
            strings = shared
        elif kind == _EOF:
            break
    places.sort()
    total = text = 0
    most = max(_FEWEST_TEXT, _TEXT_A_BYTE * size)
    for place, stop in itertools.pairwise([*places, len(stream)]):
        if place < at:  # at: where the globals end
            _overlap()
        rows, columns, held = _span(stream, place, stop, strings)
        _refuse_span(rows, columns)
        total += max(rows, 0) * max(columns, 0)
        text += held
        if text > most:
            msg = (
                f"the workbook's shared strings and shared formulas make past the {most} bytes of text a workbook of"
                f" {size} bytes is read to, a shared string counted twice a cell naming it"
            )
            raise ReadError(msg)
    if total > _excel._SPAN_MAX:
        msg = (
            f"the workbook's sheets span {total} cells in all, past the {_excel._SPAN_MAX} cells its sheets are read to"
        )
        raise ReadError(msg)


def _overlap() -> typing.NoReturn:
    msg = "the workbook's sheets overlap each other or its globals: calamine would read their records twice"
    raise ReadError(msg)


def _span(stream: bytes, place: int, stop: int, strings: list[int]) -> tuple[int, int, int]:
    """Return the rows, columns and text of the grid calamine builds of the sheet at *place* of *stream*.

    A record reaching *stop*, where the next part of the stream begins, raises ReadError. A cell record too short for
    its row and column, which calamine refuses with its workbook, places none, as does a LABELSST naming no string of
    the workbook's (*strings*, their lengths), which calamine skips.
    """
    at, formula, text = place, (0, 0), 0  # formula: a STRING's place, the FORMULA's before it
    low_row = low_column = 1 << 32
    high_row = high_column = -1
    opened, nested = False, 0  # the sheet's own BOF read, and the substreams it is inside
    shared_cells = longest = wide = 0
    while at + 4 <= len(stream):
        if at >= stop:
            _overlap()
        if (read := _record(stream, at)) is None:
            break
        kind, data, _, at = read
        if nested:
            nested += (kind == _BOF) - (kind == _EOF)
            continue
        string = _named(data, strings) if kind == _LABELSST else None
        if kind == _BOF:
            nested, opened = nested + opened, True
            continue
        if (kind in _BIFF_CELLS and len(data) >= 4) or string is not None:
            row, first = _word(data, 0), _word(data, 2)
            last = first + _run(data) - 1 if kind == _MULRK else first
            if kind == _FORMULA:
                formula = (row, first)
                shared_cells += _is_shared(data)
            text += 2 * (string or 0)
        elif kind == _STRING:
            row, first = formula
            last = first
        elif kind in {_SHARED, _ARRAY}:
            tokens = len(data) - (8 if kind == _SHARED else 12)
            if len(data) >= 6 and tokens > 0:
                longest = max(longest, tokens)
                wide += data[5] - data[4] >= _WIDE
            continue
        elif kind == _EOF:
            break
        else:
            continue
        low_row, high_row = min(low_row, row), max(high_row, row)
        low_column, high_column = min(low_column, first), max(high_column, last)
    text += shared_cells * (longest + wide)
    return int(high_row - low_row + 1), int(high_column - low_column + 1), text


def _named(data: bytes, strings: list[int]) -> int | None:
    """Return the length of the shared string a LABELSST's *data* names, or ``None``: too short, or naming none."""
    if len(data) < 10:
        return None
    index = _word(data, 6, 4)
    return strings[index] if index < len(strings) else None


def _is_shared(data: bytes) -> bool:
    """Return whether a FORMULA's *data* is a shared formula's cell: tokens past 0, all in it, the first a PtgExp."""
    tokens = data[20:]
    count = _word(tokens, 0)
    return len(tokens) >= 3 and count > 0 and len(tokens) >= 2 + count and tokens[2] == 0x01


def _run(data: bytes) -> int:
    """Return how many cells calamine reads of the MULRK record *data*: none of one it refuses.

    Its cells are the 6-byte runs between its first column and its last, which calamine checks against the record's
    size in 16-bit arithmetic, so a last column before the first wraps.
    """
    size = len(data)
    if size < 6:
        return 0
    first, stated = _word(data, 2), _word(data, size - 2)
    return (size - 6) // 6 if size == 6 + 6 * ((stated - first + 1) & 0xFFFF) else 0


class _Reader:
    """A record's data read on into its CONTINUE records, as calamine's ``Record`` reads it."""

    def __init__(self, data: bytes, continues: list[bytes]) -> None:
        self.data, self.continues = data, list(continues)

    def next(self) -> bool:
        """Move to the next CONTINUE record, if any."""
        if not self.continues:
            return False
        self.data = self.continues.pop(0)
        return True

    def number(self, width: int) -> int | None:
        """Return the next *width* bytes' little-endian number: ``None`` where fewer are left, where calamine panics."""
        if len(self.data) < width:
            return None
        number, self.data = _word(self.data, 0, width), self.data[width:]
        return number

    def skip(self, count: int) -> bool:
        """Skip *count* bytes, on into the CONTINUE records: false past them all."""
        while count > 0:
            if not self.data and not self.next():
                return False
            step = min(count, len(self.data))
            self.data, count = self.data[step:], count - step
        return True

    def characters(self, count: int, *, high: bool) -> int | None:
        """Return the UTF-8 length of *count* characters, each run to a CONTINUE record decoded alone, as calamine."""
        length = 0
        while count > 0:
            read = min(count, len(self.data) // 2 if high else len(self.data))
            used = 2 * read if high else read
            chunk, self.data = self.data[:used], self.data[used:]
            text = chunk.decode("utf-16-le", "replace") if high else chunk.decode("latin-1")
            length, count = length + len(text.encode()), count - read
            if count > 0:
                if not self.next() or not self.data:
                    return None
                high, self.data = bool(self.data[0] & 0x1), self.data[1:]
        return length


def _strings(data: bytes, continues: list[bytes]) -> list[int] | None:
    """Return the UTF-8 lengths of an SST's shared strings, as ``parse_sst`` reads them; ``None`` where it fails."""
    if len(data) < 8:
        return None
    reader, lengths = _Reader(data[8:], continues), list[int]()
    while reader.data or reader.next():
        if not reader.data:
            lengths.append(0)  # calamine reads an empty CONTINUE record as an empty string
            continue
        if len(reader.data) < 3:
            return None
        count, flags, reader.data = _word(reader.data, 0), reader.data[2], reader.data[3:]
        runs = reader.number(2) if flags & 0x8 else 0
        extra = reader.number(4) if flags & 0x4 else 0
        if runs is None or extra is None or (length := reader.characters(count, high=bool(flags & 0x1))) is None:
            return None
        lengths.append(length)
        if not reader.skip(runs * 4) or not reader.skip(extra):
            return None
    return lengths
