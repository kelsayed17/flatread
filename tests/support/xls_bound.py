"""The Python reading of an Excel 97 or 95 workbook's bound, kept as the oracle the native core's is held to.

``rust/xls.rs`` ports it, word for word: the native core refuses each body this refuses, by the same words, and
passes the rest (``tests/test_native.py``, a hypothesis test over the compound builder's crafted files). It reads
the caps from :mod:`flatread._excel` as it runs, as the native core is handed them, so a test's monkeypatch reaches
both. It is the reading flatread's ``_excel`` held, but for its name: ``check(body)``.
"""

import itertools
import struct
import typing
from typing import Final

from flatread import _excel
from flatread.errors import ReadError

#: An Excel 97 or 95 workbook's opening, a compound document's. The BIFF records calamine reads as it opens one: the
#: globals' BOUNDSHEETs, each placing a sheet in the stream, to their EOF; then each sheet from its place to its EOF,
#: its DIMENSIONS, by which calamine reserves room for its cells, and its cells (a BLANK or MULBLANK it does not read),
#: each record opening with its row and column, a MULRK a run of them; a STRING, a formula's text, is a cell at the
#: place of the FORMULA before it, A1 before any. A sheet's BOF past its first opens a substream nested in it (an
#: embedded chart's), whose records, to its own EOF, are none of the sheet's.
_BOF: Final = 0x0809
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
    """Raise ReadError for a sheet of *rows* by *columns*, past the cells or the columns a sheet is read to."""
    if rows > 0 and (
        columns > _excel._COLUMNS_MAX or rows * columns > _excel._SPAN_MAX
    ):  # a sheet of no cell spans none
        msg = (
            f"a sheet of the workbook {spans} {rows} rows by {columns} columns, past the {_excel._SPAN_MAX} cells and"
            f" {_excel._COLUMNS_MAX} columns a sheet is read to"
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
#: The streams calamine reads a workbook from, the first the document holds, in turn, in any case: an Excel 97's, a
#: 95's.
_WORKBOOK_STREAMS: Final = (b"workbook", b"book")


def _words(chunk: bytes | memoryview) -> list[int]:
    """Return *chunk*'s whole little-endian 32-bit words, as calamine reads a sector's ids."""
    return list(struct.unpack_from(f"<{len(chunk) // 4}I", chunk))


class _Compound:
    """A compound document's sectors and directory, read as calamine reads them (its ``cfb`` module).

    Its sectors are of 512 or 4,096 bytes after the header, which fills the first; its FAT is the sectors its DIFAT
    lists, the header's 109 ids and its chain of DIFAT sectors; its directory is a chain, of 128-byte entries, the
    first the root, whose stream is the mini stream. A document calamine cannot read raises ReadError, as does a chain
    that loops, which calamine follows without end, and a DIFAT listing a FAT sector twice, which calamine reads twice.
    """

    def __init__(self, body: bytes) -> None:
        shift, mini_shift = struct.unpack_from("<HH", body, 30) if len(body) >= _HEADER else (0, 0)
        if shift not in {9, 12} or mini_shift != 6:
            _not_compound(f"its {len(body)} bytes are no compound document of sectors of 512 or 4,096 bytes")
        self.size = 1 << shift
        if len(body) < self.size:
            _not_compound("its header is cut")
        self.data, self.last = memoryview(body)[self.size :], len(body) // self.size
        difat, sid, seen = _words(body[76:_HEADER]), struct.unpack_from("<I", body, 68)[0], set()
        while sid < _RESERVED:  # each DIFAT sector's last word is the next one's
            if sid in seen:
                _not_compound(f"its DIFAT loops at sector {sid}")
            seen.add(sid)
            difat += _words(self.sector(sid))
            sid = difat.pop()
        self.fat, listed = [], set()
        for sid in (sid for sid in difat if sid < _DIFAT_SECTOR):
            # calamine reads a FAT sector each time the DIFAT lists it: one listed over and over is a FAT of many bodies
            if sid in listed:
                _not_compound(f"its DIFAT lists the FAT's sector {sid} twice")
            listed.add(sid)
            self.fat += _words(self.sector(sid))
        # A last entry cut short calamine drops: the directory is its whole entries.
        directory = self.chain(struct.unpack_from("<I", body, 48)[0], self.fat)
        entries = [directory[at : at + 128] for at in range(0, len(directory) - 127, 128)]
        self.names = [entry[:64].decode("utf-16-le", "replace").partition("\x00")[0] for entry in entries]
        self.starts = [struct.unpack_from("<I", entry, 116)[0] for entry in entries]
        # A stream's length: 32 bits beside sectors of 512 bytes, 64 beside sectors of 4,096.
        wide = "<I" if self.size == _HEADER else "<Q"
        self.lengths = [struct.unpack_from(wide, entry, 120)[0] for entry in entries]
        if not self.starts or (struct.unpack_from("<H", body, 26)[0] != 3 and self.starts[0] == _END_OF_CHAIN):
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
        named = [name.encode().lower() for name in self.names]  # bytes.lower(): ASCII's letters alone, as calamine's
        found = next((named.index(stream) for stream in _WORKBOOK_STREAMS if stream in named), None)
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


def check(body: bytes) -> None:
    """Refuse an Excel 97 or 95 workbook *body* whose sheets calamine would build, or reserve room for, past the caps.

    calamine builds each sheet's span, from its first filled cell to its last (a BLANK cell is none), as one dense grid
    as it opens the workbook, having reserved room for the cells its DIMENSIONS record declares: a span or a declared
    one past the cells or the columns a sheet is read to is refused, as are sheets spanning past those cells in all. The
    records are those calamine reads: of the workbook stream it reads (:class:`_Compound`), the globals to their EOF,
    then each sheet from the place its BOUNDSHEET record gives to its own EOF; a record cut short ends them, as it ends
    calamine's read with an error. Sheets whose records overlap each other's or the globals', which calamine would read
    twice, are refused.
    """
    if (stream := _Compound(body).workbook()) is None:  # no workbook in it, which calamine refuses
        return
    padded, end, at, places = stream + bytes(4), len(stream), 0, []  # padded: a head read at the stream's end
    while at + 4 <= end:
        kind, size, low, high = _HEAD.unpack_from(padded, at)
        if at + 4 + size > end:
            break
        at += 4 + size
        if kind == _BOUNDSHEET and size >= 4:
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
    if total > _excel._SPAN_MAX:
        msg = (
            f"the workbook's sheets span {total} cells in all, past the {_excel._SPAN_MAX} cells its sheets are read to"
        )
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
    opened, nested = False, 0  # the sheet's own BOF read, and the substreams it is inside
    while at + 4 <= end:
        if at >= stop:
            _overlap()
        kind, size, row, first = unpack(stream, at)
        if at + 4 + size > end:
            break
        data, at = at + 4, at + 4 + size
        if nested:
            nested += (kind == _BOF) - (kind == _EOF)
            continue
        if kind == _BOF:
            nested, opened = nested + opened, True
            continue
        if kind in _BIFF_CELLS and size >= 4:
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
    if size < 6:
        return 0
    first, stated = _word(stream, at + 2), _word(stream, at + size - 2)
    return (size - 6) // 6 if size == 6 + 6 * ((stated - first + 1) & 0xFFFF) else 0


def _declared(data: bytes) -> tuple[int, int] | None:
    """Return the rows and columns a DIMENSIONS record's *data* has calamine reserve room for, as it reads them.

    A BIFF8 record's rows are 32 bits, a BIFF5 one's 16 (one of 16 bytes is a BIFF8 one, its last two ignored); its last
    row and column are one past the sheet's, and a first column past :data:`_COLUMN_U`, or past the last, is read as 0.
    A last row before the first wraps the rows at 2^32, as calamine's subtraction does. ``None`` for a record of another
    size, which calamine refuses with its workbook.
    """
    match len(data):
        case 10:
            first, last, low, high = _word(data, 0), _word(data, 2), _word(data, 4), _word(data, 6)
        case 14 | 16:
            first, last, low, high = _word(data, 0, 4), _word(data, 4, 4), _word(data, 8), _word(data, 10)
        case _:
            return None
    if low > _COLUMN_U or high < low:
        low = 0
    if not last or not high:  # no span declared: calamine reserves one cell
        return 1, 1
    return (last - first) % (1 << 32), high - low
