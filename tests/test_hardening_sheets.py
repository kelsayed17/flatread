"""Hostile, damaged and misleading workbooks read by ``Sheet``, and how often a read loads one.

The guarantees of the workbook module (``flatread._excel``) and of a sheet's reading: a sheet spanning past what
calamine is let build refused before it loads, a body that is no readable workbook refused, a BIFF cell xlrd cannot
read named, a misleading cell refused or read as its kind, never as another value, and the opens and loads each kind
of read pays.
"""

import collections
import datetime as dt
import io
import re
import struct
import typing
import zipfile
import zoneinfo
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import msgspec
import polars as pl
import pytest
from xlrd import compdoc

import flatread as fr
from flatread import _excel, _native
from flatread import extend as fx
from flatread._model import _KIND
from flatread.errors import RaggedRowError, ReadError, UnknownLayoutError
from tests.support import workbooks, xls_bound
from tests.support.compound import FREE, compound, with_word
from tests.support.workbooks import FIRST_SHEET, swapped
from tests.support.xlsx import Cell, workbook

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def _raw(*rows: str) -> bytes:
    """Return an xlsx of one sheet ``S`` whose ``sheetData`` is *rows*, raw XML (style 1 is a date's)."""
    book = workbook({"S": [["x"]]})
    data = f"<sheetData>{''.join(rows)}</sheetData>".encode()
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(book)) as archive, zipfile.ZipFile(out, "w") as patched:
        for name in archive.namelist():
            part = archive.read(name)
            if name == "xl/worksheets/sheet1.xml":
                part = re.sub(rb"<sheetData>.*</sheetData>", data, part)
            patched.writestr(name, part)
    return out.getvalue()


def _text(ref: str, text: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


def _day(ref: str, serial: float) -> str:
    return f'<c r="{ref}" s="1"><v>{serial!r}</v></c>'


def _zip(name: str, member: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, member)
    return out.getvalue()


def _grid(body: bytes, sheet: str | None = None, *, nulls: frozenset[str] = frozenset()) -> pl.DataFrame:
    """Return the text of *sheet*'s grid as ``Sheet`` reads it, the workbook's one sheet for ``None``, *nulls* none."""
    return fr.Sheet(sheet=sheet).grid(io.BytesIO(body), fx.ReadContext(body=body, null_values=nulls)).text


class _Day(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, fr.Label("Day")]


class _DayText(msgspec.Struct, frozen=True, gc=False):
    """A plain field over the date column, so its read tries the sheet's one typed load first."""

    day: Annotated[str | None, fr.Label("Day")]


class _Count(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int | None, fr.Label("Count")]


class _Share(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    share: Annotated[float | None, fr.Label("Share")]


class _Note(msgspec.Struct, frozen=True, gc=False):
    note: Annotated[str | None, fr.Label("Note")]


def _sheet(*cells: Cell, label: str = "Count") -> bytes:
    return workbook({"S": [["Name", label], *(["a", cell] for cell in cells)]})


# --- A date cell of no date is a ReadError, at its source ---

_NO_DATE = _raw(f'<row r="1">{_text("A1", "Day")}</row>', f'<row r="2">{_day("A2", -1e13)}</row>')


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(lambda: fr.Reader(_DayText, fr.Sheet(sheet="S")).rows(_NO_DATE), id="a typed read"),
        pytest.param(lambda: fr.Reader(_Day, fr.Sheet(sheet="S"), null_values=["."]).rows(_NO_DATE), id="the grid"),
        pytest.param(lambda: fr.Reader(_Note, fr.Sheet(sheet="S"), table=fr.Cut()).rows(_NO_DATE), id="Cut"),
        pytest.param(lambda: _grid(_NO_DATE), id="the grid alone"),
        pytest.param(
            lambda: fr.Reader(_Note, fr.Sheet(sheet=0), table=fr.Found(key="note")).rows(_NO_DATE), id="Found"
        ),
    ],
)
def test_a_date_cell_of_no_date_is_a_read_error_naming_its_cell(read: Callable[[], object]) -> None:
    """A date cell of serial -1e13, some 27 billion years before 1900, whatever reads the sheet.

    fastexcel's calamine panicked on it (``TimeDelta::milliseconds out of bounds``); a date cell of a year past 9999
    read as its text, ``+10113-09-19 00:00:00``. Each is refused, as xlrd's reading of a BIFF3 or BIFF4 one is.
    """
    with pytest.raises(ReadError, match=r"^the cell A2 is a date cell of no date: its serial is -10000000000000$"):
        read()


@pytest.mark.parametrize("serial", [3e6, -7e5, float("nan")], ids=["past 9999", "before the year 1", "nan"])
def test_a_date_cell_outside_the_years_a_date_holds_is_refused(serial: float) -> None:
    body = _raw(f'<row r="1">{_text("A1", "Day")}</row>', f'<row r="2">{_day("A2", serial)}</row>')
    with pytest.raises(ReadError, match=r"^the cell A2 is a date cell of no date: its serial is ") as caught:
        _grid(body)
    assert caught.value.row == 2


# --- A text cell in a boolean field ---


class _Flagged(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("A")]
    held: Annotated[bool | None, fr.Label("F")]


class _Held(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("A")]
    held: Annotated[bool, fr.Label("F")]


@pytest.mark.parametrize("row", [_Flagged, _Held])
@pytest.mark.parametrize("word", ["true", "false"])
def test_a_text_true_or_false_under_a_boolean_cell_reads_as_its_boolean(row: type[msgspec.Struct], word: str) -> None:
    """A boolean field's text cell is typed by the text readers' rules: ``true`` or ``false``, or refused."""
    body = workbook({"S": [["A", "F"], ["x", True], ["y", word]]})
    rows = fr.Reader(row, fr.Sheet(sheet="S")).rows(body)
    assert [msgspec.structs.astuple(read) for read in rows] == [("x", True), ("y", word == "true")]


# --- A text cell in a number field ---


@pytest.mark.parametrize("text", ["1e3", "1.0", "+5", "05", "inf", "nan", "1E400", "Infinity"])
@pytest.mark.parametrize("number", [1, None], ids=["beside a number", "alone"])
def test_a_text_cell_its_float_load_reads_as_a_number_is_no_number_cell_in_an_int_field(
    text: str, number: int | None
) -> None:
    """Refused as a text cell, which a number field does not read."""
    body = _sheet(*([number] if number is not None else []), text)
    row = 3 if number is not None else 2
    with pytest.raises(ReadError, match=f"^the 'Count' cell '{re.escape(text)}' is not a number cell: row {row}$"):
        fr.Reader(_Count, fr.Sheet(sheet="S")).rows(body)


@pytest.mark.parametrize("text", ["1e3", "2.50", ".5", "+2.5", "nan", "-inf"])
def test_a_text_cell_its_float_load_reads_as_a_number_is_no_number_cell_in_a_float_field(text: str) -> None:
    """Refused as a text cell, which a float field does not read."""
    with pytest.raises(ReadError, match=f"^the 'Share' cell '{re.escape(text)}' is not a number cell: row 3$"):
        fr.Reader(_Share, fr.Sheet(sheet="S")).rows(_sheet(1.5, text, label="Share"))


def test_number_cells_of_every_shape_read() -> None:
    """Numbers whose text fastexcel wrote otherwise: no exponent past 1e15, a negative zero, a tiny number's ``0``."""
    numbers = [1e20, -0.0, 1 / 3, 1.5e-10, -2.5, 0.1 + 0.2]
    body = _sheet(*numbers, ".", label="Share")
    assert [row.share for row in fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=["."]).rows(body)] == [
        *numbers,
        None,
    ]


class _CountText(msgspec.Struct, frozen=True, gc=False):
    """A count whose cells a sheet may store as text (``NumberText``)."""

    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int | None, fr.Label("Count"), fr.NumberText()]


class _ShareText(msgspec.Struct, frozen=True, gc=False):
    """A share whose cells a sheet may store as text (``NumberText``)."""

    name: Annotated[str, fr.Label("Name")]
    share: Annotated[float | None, fr.Label("Share"), fr.NumberText()]


_TEXT_NUMBERS = fr.Sheet(sheet="S")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("1e3", "is not a whole number"),
        ("1.0", "is not a whole number"),
        ("+5", "is not a whole number"),
        ("inf", "is not a whole number"),
        ("99999999999999999999", "is not a whole number of 64 bits"),
    ],
)
def test_a_number_text_sheet_reads_an_int_fields_text_strictly(text: str, message: str) -> None:
    with pytest.raises(ReadError, match=f"the 'Count' cell '{re.escape(text)}' {message}: row 3"):
        fr.Reader(_CountText, _TEXT_NUMBERS).rows(_sheet(1, text))


def test_a_number_text_sheet_reads_whole_numbers_and_decimals_written_as_text() -> None:
    assert fr.Reader(_CountText, _TEXT_NUMBERS).rows(_sheet(1, "-12", "007", "9007199254740993")) == [
        _CountText("a", 1),
        _CountText("a", -12),
        _CountText("a", 7),
        _CountText("a", 9007199254740993),
    ]
    shares = fr.Reader(_ShareText, _TEXT_NUMBERS).rows(_sheet(0.6, "1.03", ".5", "-2", label="Share"))
    assert [row.share for row in shares] == [0.6, 1.03, 0.5, -2.0]


@pytest.mark.parametrize("text", ["1e3", "nan", "inf", "1,5"])
def test_a_number_text_sheet_reads_a_float_fields_text_as_a_decimal_only(text: str) -> None:
    with pytest.raises(ReadError, match=f"the 'Share' cell '{re.escape(text)}' is not a number: row 3"):
        fr.Reader(_ShareText, _TEXT_NUMBERS).rows(_sheet(1.5, text, label="Share"))


def test_a_number_text_sheet_refuses_a_number_cell_that_is_no_whole_number() -> None:
    """A number cell of ``3.0000000004``, named by every digit it holds, not its rounded text ``3``."""
    with pytest.raises(ReadError, match=r"^the 'Count' cell '3\.0000000004' is not a whole number: row 2$"):
        fr.Reader(_CountText, _TEXT_NUMBERS).rows(_sheet(3.0000000004))


# --- A whole number past 64 bits ---


@pytest.mark.parametrize("null_values", [[], ["."]], ids=["the one load", "the grid"])
def test_a_number_cell_past_64_bits_is_no_int(null_values: list[str]) -> None:
    with pytest.raises(ReadError, match="the 'Count' cell '100000000000000000000' is not a whole number of 64 bits"):
        fr.Reader(_Count, fr.Sheet(sheet="S"), null_values=null_values).rows(_sheet(1, 1e20))


@pytest.mark.parametrize("null_values", [[], ["."]], ids=["the one load", "the grid"])
def test_a_number_cell_reads_whole_numbers_below_2_to_the_53_only(null_values: list[str]) -> None:
    """A number cell is a double: 2**53 + 1 written in its XML loads as 2**53, so neither is read as an int."""
    reader = fr.Reader(_Count, fr.Sheet(sheet="S"), null_values=null_values)
    assert [row.count for row in reader.rows(_sheet(2**53 - 1, -(2**53 - 1)))] == [2**53 - 1, -(2**53 - 1)]
    for written in (2**53, 2**53 + 1, -(2**53), 2.0**63 - 1024):
        with pytest.raises(ReadError, match=r"is not a whole number a number cell holds exactly \(below 2\*\*53\)"):
            reader.rows(_sheet(written))


# --- One reader, many bodies ---


class _Row(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    n: Annotated[int, fr.Label("N")]


_BOOK = workbook({"Data": [["Name", "N"], ["a", 1], ["b", 2]]})


def test_a_preamble_sheets_checks_name_each_bodys_own_rows() -> None:
    """One shared reader, two bodies whose headers stand on rows 3 and 1: an empty cell names its sheet row."""
    reader = fr.Reader(_Row, fr.Sheet(sheet="Data"), table=fr.Preamble())
    deep = workbook({"Data": [["title"], [], ["Name", "N"], ["a", 1], ["b", None]]})
    shallow = workbook({"Data": [["Name", "N"], ["b", None]]})
    for body, row in [(deep, 5), (shallow, 2), (deep, 5)]:
        with pytest.raises(ReadError, match=rf"\['N'\] columns have an empty cell.*row {row}"):
            reader.rows(body)
    zipped = fr.Reader(_Row, fr.Sheet(sheet="Data"), table=fr.Preamble(), source=fr.Zip(re.compile(r".*\.xlsx")))
    with pytest.raises(ReadError, match=r"\['N'\] columns have an empty cell.*row 5"):
        zipped.rows(_zip("a.xlsx", deep))


# --- BIFF cells xlrd fails on, and Excel's day 60 ---


def _record(kind: int, body: bytes) -> bytes:
    return struct.pack("<HH", kind, len(body)) + body


def _biff3(*cells: bytes) -> bytes:
    """Return a BIFF3 worksheet: a header ``When`` in A1, then *cells*; XF 1 is a date's."""
    formats = b"".join(_record(0x001E, bytes([len(f)]) + f.encode()) for f in ("General", "mm/dd/yyyy"))
    xfs = b"".join(_record(0x0243, bytes([0, f]) + bytes(10)) for f in (0, 1))
    header = _record(0x0204, struct.pack("<HHHH", 0, 0, 0, 4) + b"When")
    bof = _record(0x0209, struct.pack("<HHH", 0, 0x10, 0))
    return bof + formats + xfs + header + b"".join(cells) + _record(0x000A, b"")


def _biff_date(serial: float) -> bytes:
    return _record(0x0203, struct.pack("<HHHd", 1, 0, 1, serial))


class _When(msgspec.Struct, frozen=True, gc=False):
    """A date cell's text, which a text field holds only marked ``AsWritten()``."""

    when: Annotated[str, fr.Label("When"), fr.AsWritten()]


@pytest.mark.parametrize(
    ("cell", "message"),
    [
        pytest.param(_biff_date(1e20), "the cell A2 is a date cell of no date: its serial is 1e[+]20", id="1e20"),
        pytest.param(_biff_date(-1e6), "the cell A2 is a date cell of no date", id="-1e6"),
        pytest.param(_biff_date(float("inf")), "the cell A2 is a date cell of no date", id="inf"),
        pytest.param(_biff_date(float("nan")), "the cell A2 is a date cell of no date", id="nan"),
        pytest.param(_biff_date(60.0), "the cell A2 is Excel's day 60, 1900-02-29", id="day 60"),
        pytest.param(_biff_date(60.75), "the cell A2 is Excel's day 60, 1900-02-29", id="day 60 at 18:00"),
        pytest.param(
            _record(0x0205, struct.pack("<HHHBB", 1, 0, 0, 0x99, 1)),
            "the cell A2 is an error cell of a code none of Excel's: 0x99",
            id="error code",
        ),
    ],
)
def test_a_biff_cell_xlrd_cannot_read_is_named(cell: bytes, message: str) -> None:
    with pytest.raises(ReadError, match=message):
        fr.Reader(_When, fr.Sheet()).rows(_biff3(cell))


def test_biff_days_around_excels_day_60_read() -> None:
    assert fr.Reader(_When, fr.Sheet()).rows(_biff3(_biff_date(59.0))) == [_When("1900-02-28 00:00:00")]
    assert fr.Reader(_When, fr.Sheet()).rows(_biff3(_biff_date(61.0))) == [_When("1900-03-01 00:00:00")]


class _Moment(msgspec.Struct, frozen=True, gc=False):
    at: Annotated[dt.datetime, fr.Label("Day")]


class _DayAndNumber(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, fr.Label("Day")]
    n: Annotated[int, fr.Label("N")]


@pytest.mark.parametrize("null_values", [[], ["."]], ids=["no words for none", "a word for none"])
@pytest.mark.parametrize(("row", "serial"), [(_Day, 60.0), (_Moment, 60.5)], ids=["date", "datetime"])
def test_a_date_cell_on_excels_day_60_is_refused(
    null_values: list[str], row: type[msgspec.Struct], serial: float
) -> None:
    # calamine reads serial 60, the 1900-02-29 Excel's 1900 system counts, as serial 59's day: the cell is refused,
    # as a BIFF3 or BIFF4 one is, beside a cell of day 59 itself.
    body = _raw(
        f'<row r="1">{_text("A1", "Day")}</row>',
        f'<row r="2">{_day("A2", 59.0)}</row>',
        f'<row r="3">{_day("A3", serial)}</row>',
    )
    with pytest.raises(ReadError, match=r"^the cell A3 is Excel's day 60, 1900-02-29, which no calendar has$"):
        fr.Reader(row, fr.Sheet(sheet="S"), null_values=null_values).rows(body)


def test_a_day_60_date_cell_is_refused_wherever_the_sheet_holds_it() -> None:
    # Above the header, outside the table: refused as xlrd's reading of a BIFF3 or BIFF4 workbook refuses it.
    body = _raw(
        f'<row r="1">{_day("A1", 60.0)}</row>',
        f'<row r="2">{_text("A2", "Day")}</row>',
        f'<row r="3">{_day("A3", 61.0)}</row>',
    )
    with pytest.raises(ReadError, match=r"^the cell A1 is Excel's day 60, 1900-02-29, which no calendar has$"):
        fr.Reader(_Day, fr.Sheet(sheet="S"), table=fr.Header(header_row=2)).rows(body)


class _Written(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[str, fr.Label("Day"), fr.AsWritten()]


def test_a_number_cell_of_60_under_a_day_59_date_cell_is_no_date_cell() -> None:
    # The date cell has the column loaded as durations, where the number cell is 60 days too: it is no date cell.
    body = _raw(
        f'<row r="1">{_text("A1", "Day")}</row>',
        f'<row r="2">{_day("A2", 59.0)}</row>',
        '<row r="3"><c r="A3"><v>60</v></c></row>',
    )
    assert fr.Reader(_Written, fr.Sheet(sheet="S")).rows(body) == [_Written("1900-02-28 00:00:00"), _Written("60")]


def test_a_number_cell_of_60_is_no_date_cell_and_the_day_59_beside_it_reads() -> None:
    body = _raw(
        f'<row r="1">{_text("A1", "Day")}{_text("B1", "N")}</row>',
        f'<row r="2">{_day("A2", 59.0)}<c r="B2"><v>60</v></c></row>',
    )
    assert fr.Reader(_DayAndNumber, fr.Sheet(sheet="S")).rows(body) == [_DayAndNumber(dt.date(1900, 2, 28), 60)]


def test_days_59_and_61_read_as_their_dates() -> None:
    body = _raw(f'<row r="1">{_text("A1", "Day")}</row>', f'<row r="2">{_day("A2", 59.0)}</row>')
    assert fr.Reader(_Day, fr.Sheet(sheet="S")).rows(body) == [_Day(dt.date(1900, 2, 28))]
    body = _raw(f'<row r="1">{_text("A1", "Day")}</row>', f'<row r="2">{_day("A2", 61.0)}</row>')
    assert fr.Reader(_Day, fr.Sheet(sheet="S")).rows(body) == [_Day(dt.date(1900, 3, 1))]


# --- A date's or a time's column, read typed in one load as its grid reads it ---


def _column(*cells: str, edit: tuple[str, bytes, bytes] | None = None) -> bytes:
    """Return an xlsx of one sheet ``S``: a header ``When`` over *cells*, each a cell's XML at ``A?``, its row's.

    *edit* swaps a part's text once (:func:`tests.support.workbooks.swapped`): a 1904 workbook, a style a duration's.
    """
    body = _raw(
        f'<row r="1">{_text("A1", "When")}</row>',
        *(f'<row r="{r}">{cell.replace("A?", f"A{r}")}</row>' for r, cell in enumerate(cells, 2)),
    )
    return body if edit is None else swapped(body, *edit)


def _clock(ref: str, serial: float) -> str:
    """Return a number cell of Excel's built-in time format (style 2): a time of day, a duration's if restyled."""
    return f'<c r="{ref}" s="2"><v>{serial!r}</v></c>'


#: A 1904 workbook (serial 0 is 1904-01-01), and the time style made ``[h]:mm:ss``, a duration's (format 46).
_1904 = ("xl/workbook.xml", b"<sheets>", b'<workbookPr date1904="1"/><sheets>')
_DURATIONS = ("xl/styles.xml", b'numFmtId="21"', b'numFmtId="46"')

#: Each sheet's ``When`` cells, and whether its typed read takes its grid: the grid's reading reads every one the same.
_MOMENT_SHEETS: list[tuple[str, bytes, bool]] = [
    ("dates", _column(_day("A?", 46024.0), _day("A?", 46025.0)), True),
    ("times of day", _column(_clock("A?", 0.375), _clock("A?", 0.75)), True),
    ("dates and times of day", _column(_day("A?", 46024.0), _clock("A?", 0.5)), True),
    ("a date with a time of day", _column(_day("A?", 46024.5)), True),
    ("a time to the millisecond", _column(_day("A?", 46024.123456789)), True),
    ("day 59, 1900-02-28", _column(_day("A?", 59.0), _day("A?", 61.0)), True),
    ("day 60, 1900-02-29", _column(_day("A?", 61.0), _day("A?", 60.0)), False),
    ("day 61, 1900-03-01", _column(_day("A?", 61.0)), True),
    ("a 1904 workbook", _column(_day("A?", 0.0), _day("A?", 60.0), edit=_1904), True),
    ("a 1904 workbook's 1900-02-28", _column(_day("A?", -1403.0), edit=_1904), True),
    ("a date before 1900", _column(_day("A?", -5.0)), True),
    ("a year past 9999", _column(_day("A?", 3e6)), False),
    ("durations", _column(_clock("A?", 1.5), _clock("A?", 60.0), edit=_DURATIONS), False),
    ("a duration beside a date", _column(_day("A?", 46024.0), _clock("A?", 0.5), edit=_DURATIONS), True),
    ("ISO 8601 dates", _column('<c r="A?" t="d"><v>2026-01-02T10:30:00</v></c>'), True),
    ("an ISO 8601 date of no time", _column('<c r="A?" t="d"><v>2026-01-02</v></c>'), True),
    ("an ISO 8601 date beside a date", _column(_day("A?", 46024.0), "<c r='A?' t = 'd'><v>2026-01-03</v></c>"), False),
    ("text dates", _column(_text("A?", "2026-01-02"), _text("A?", "2026-01-03")), True),
    ("text dates written %d/%m/%Y", _column(_text("A?", "02/01/2026")), True),
    ("text times", _column(_text("A?", "2026-01-02 09:30")), True),
    ("text written as a date cell's", _column(_text("A?", "2026-01-02 00:00:00")), True),
    ("a text date beside a date", _column(_day("A?", 46024.0), _text("A?", "2026-01-03")), False),
    ("a cell of spaces, a row the grid finds empty", _column(_text("A?", "2026-01-02"), _text("A?", "  ")), False),
    ("a number beside a date", _column(_day("A?", 46024.0), '<c r="A?"><v>46025</v></c>'), False),
    ("numbers", _column('<c r="A?"><v>198803</v></c>'), False),
    ("a boolean", _column('<c r="A?" t="b"><v>1</v></c>'), False),
    ("an error cell", _column(_day("A?", 46024.0), '<c r="A?" t="e"><v>#N/A</v></c>'), False),
    ("an empty cell", _column(_day("A?", 46024.0), '<c r="A?" s="1"/>', _day("A?", 46025.0)), False),
]

_WHEN = fr.Label("When")
#: The fields a sheet's moments are read by: a date's (by ISO 8601's format and another), a time's, in a zone or none.
_MOMENT_FIELDS: dict[str, object] = {
    "date": Annotated[dt.date | None, _WHEN],
    "date written %d/%m/%Y": Annotated[dt.date | None, _WHEN, fr.Format("%d/%m/%Y")],
    "datetime": Annotated[dt.datetime | None, _WHEN],
    "datetime in UTC": Annotated[dt.datetime | None, _WHEN, fr.Format("%Y-%m-%d %H:%M", time_zone="UTC")],
    "datetime in New York": Annotated[
        dt.datetime | None, _WHEN, fr.Format("%Y-%m-%d %H:%M", time_zone="America/New_York")
    ],
    "time of day": Annotated[dt.time | None, _WHEN],
}


@pytest.mark.parametrize(
    ("body", "loaded"), [sheet[1:] for sheet in _MOMENT_SHEETS], ids=[sheet[0] for sheet in _MOMENT_SHEETS]
)
@pytest.mark.parametrize("field", _MOMENT_FIELDS.values(), ids=_MOMENT_FIELDS.keys())
def test_a_sheet_s_moments_read_typed_are_its_grid_s_reading(
    body: bytes,
    loaded: bool,  # noqa: FBT001 (a parameter of the test's)
    field: object,
) -> None:
    """A date's or a time's column read typed gives the grid's frame, or its error, whichever reads it.

    Each of the grid's rules holds in the typed read, or the typed read leaves the grid to the finder and the engine:
    Excel's day 60, a 1904 workbook's days, a date field's moment with a time of day, a text cell among moments and a
    column of text, a field's Format and its zone, durations, ISO 8601 date cells (text, as calamine reads their
    values) and the years a date holds.
    """
    row = msgspec.defstruct("Moment", [("when", field)], frozen=True)
    direct = fr.Reader(row, fr.Sheet(sheet="S"))
    by_grid = fr.Reader(row, fr.Sheet(sheet="S"))
    by_grid._typed = None
    assert direct._typed is not None
    try:
        grid = fr.Sheet(sheet="S").grid(io.BytesIO(body), fx.ReadContext(body=body))
    except ReadError:  # a cell the grid refuses: Excel's day 60, an error, a date of no year
        grid = None
    assert (grid is not None and fr.Sheet(sheet="S").typed(grid, direct._typed, []) is not None) is loaded
    try:
        expected = by_grid.frame(body)
    except ReadError as e:
        with pytest.raises(type(e), match=re.escape(str(e))):
            direct.frame(body)
        return
    assert direct.frame(body).equals(expected)


# --- A text field's number cell, every digit ---


class _Code(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    code: Annotated[str | None, fr.Label("Code"), fr.AsWritten()]


@pytest.mark.parametrize(
    ("cell", "text"),
    [
        (0.1234567891234, "0.1234567891234"),
        (12345.6789012345, "12345.6789012345"),
        (1.5e-10, "1.5e-10"),
        (1.5e-07, "0.00000015"),
        (2.0, "2"),
        (-0.0, "-0"),
        (1e20, "100000000000000000000"),
        (1e23, "99999999999999991611392"),  # a whole number's every digit, as the double holds it
        # Its shortest round-trip text, where fastexcel's text, rounded to nine decimals, wrote 123456789.123456791:
        (123456789.12345679, "123456789.12345679"),
        (99999999.99999999, "99999999.99999999"),
        ("0.10", "0.10"),
        ("1e3", "1e3"),
        ("0.1234567891234", "0.1234567891234"),
        (True, "true"),
    ],
)
def test_an_as_written_fields_cell_reads_with_every_digit(cell: Cell, text: str) -> None:
    """A number or boolean cell is a text field's only marked ``AsWritten()``, which keeps a word for none too."""
    body = workbook({"S": [["Name", "Code"], ["a", cell], ["b", "."]]})
    assert fr.Reader(_Code, fr.Sheet(sheet="S"), null_values=["."]).rows(body) == [_Code("a", text), _Code("b", ".")]


# --- An error cell is refused, or none where the reader's words for none name it ---


def _erred(error: str) -> bytes:
    """Return a sheet ``S`` of a header ``Name``, ``Share`` and two rows, its cell B3 the error cell *error*."""
    body = workbook({"S": [["Name", "Share"], ["a", 1.5], ["b", 2.5]]})
    return swapped(body, FIRST_SHEET, b'<c r="B3"><v>2.5</v></c>', f'<c r="B3" t="e"><v>{error}</v></c>'.encode())


@pytest.mark.parametrize("error", ["#DIV/0!", "#N/A", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#NULL!"])
def test_an_error_cell_is_refused_naming_its_cell_and_its_error(error: str) -> None:
    """The old reader, on fastexcel, read an error cell as an empty one: a ``float | None`` field's ``None``, unsaid."""
    with pytest.raises(
        ReadError, match=rf"^the cell B3 holds the error {re.escape(error)}, which is no value"
    ) as caught:
        fr.Reader(_Share, fr.Sheet(sheet="S")).rows(_erred(error))
    assert caught.value.row == 3


@pytest.mark.parametrize("error", ["#DIV/0!", "#N/A"])
def test_an_error_cell_a_word_for_none_names_holds_none(error: str) -> None:
    for null_values in ([error], [error, "."]):
        reader = fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=null_values)
        assert reader.rows(_erred(error)) == [_Share("a", 1.5), _Share("b", None)]
    with pytest.raises(ReadError, match=r"^the cell B3 holds the error #DIV/0!"):
        fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=["#N/A"]).rows(_erred("#DIV/0!"))


def test_an_error_cell_is_refused_wherever_the_sheet_holds_it() -> None:
    """Outside the table too, as Excel's day 60 is: a cell of no value is no cell a sheet is read with."""
    titled = workbook({"S": [["x"], ["Name", "Share"], ["a", 1.5]]})
    erred = swapped(titled, FIRST_SHEET, b'<t xml:space="preserve">x</t></is></c>', b"</is></c>")
    erred = swapped(erred, FIRST_SHEET, b'<c r="A1" t="inlineStr"><is></is></c>', b'<c r="A1" t="e"><v>#REF!</v></c>')
    reader = fr.Reader(_Share, fr.Sheet(sheet="S"), table=fr.Cut(header_row=2))
    assert reader.rows(titled) == [_Share("a", 1.5)]
    with pytest.raises(ReadError, match=r"^the cell A1 holds the error #REF!"):
        reader.rows(erred)


# --- A moment cell's wall time is in its field's zone ---


class _Zoned(msgspec.Struct, frozen=True, gc=False):
    at: Annotated[dt.datetime, fr.Label("At"), fr.Format("%Y-%m-%d %H:%M", time_zone="America/New_York")]


def test_a_moment_cells_wall_time_is_in_its_fields_zone_as_a_text_cells_is() -> None:
    """Noon in a New York field is noon in New York: fastexcel's cell was read as noon UTC, 07:00 there."""
    body = workbook({"S": [["At"], [dt.datetime(2026, 1, 2, 12)], ["2026-01-03 12:00"]]})
    zone = zoneinfo.ZoneInfo("America/New_York")
    expected = [_Zoned(dt.datetime(2026, 1, 2, 12, tzinfo=zone)), _Zoned(dt.datetime(2026, 1, 3, 12, tzinfo=zone))]
    assert fr.Reader(_Zoned, fr.Sheet(sheet="S")).rows(body) == expected
    assert fr.Reader(_Zoned, fr.Sheet(sheet="S"), null_values=["."]).rows(body) == expected  # the grid's reading too


def test_a_moment_cell_no_one_moment_in_its_fields_zone_is_refused() -> None:
    """2:30 on the day New York's clocks skip from 2:00 to 3:00, as a text cell of it is."""
    message = r"^the 'At' column holds a time that is no one moment in its zone"
    for cell in (dt.datetime(2026, 3, 8, 2, 30), "2026-03-08 02:30"):
        body = workbook({"S": [["At"], [cell]]})
        for null_values in ([], ["."]):
            with pytest.raises(ReadError, match=message):
                fr.Reader(_Zoned, fr.Sheet(sheet="S"), null_values=null_values).rows(body)


# --- An Excel 97 workbook's compound document, read as calamine reads it ---

#: An Excel 97 (BIFF8) workbook of boolean and error cells, made for these tests with xlwt 1.3.0 (BSD-licensed; the
#: file holds no one else's data): its sheet ``S`` writes Name, Held, Share, then ("a", True, 1.5), ("b", False,
#: #DIV/0!) and ("c", True, #N/A), each boolean and each error a BOOLERR record. Made by, in a scratch environment:
#:
#:     book = xlwt.Workbook(); sheet = book.add_sheet("S")
#:     for at, label in enumerate(("Name", "Held", "Share")): sheet.write(0, at, label)
#:     for row, (name, held, share) in enumerate((("a", True, 1.5), ("b", False, "#DIV/0!"), ("c", True, 0x2A)), 1):
#:         sheet.write(row, 0, name); sheet.write(row, 1, held)
#:         if isinstance(share, float): sheet.write(row, 2, share)
#:         else: sheet.row(row).set_cell_error(2, share)  # #N/A by its code: xlwt's map misspells it "#N/A!"
#:     book.save("booleans_and_errors.xls")
_XLWT = (Path(__file__).parent / "support" / "booleans_and_errors.xls").read_bytes()
#: Its workbook stream, 4,096 bytes of BIFF8 records and padding; and the records alone, under the mini cutoff.
_STREAM = xls_bound._Compound(_XLWT).workbook() or b""
_RECORDS = _STREAM[: _STREAM.rfind(b"\x0a\x00\x00\x00") + 4]
#: Documents of it laid out as :func:`tests.support.compound.compound` lays them out: the FAT sector 0, the directory
#: sector 1 (at offset 1,024, each entry 128 bytes); with a stream ``x`` of 4 bytes, the mini FAT sector 2.
_OWN = compound({"Workbook": _STREAM})
_TINY = compound({"Workbook": _STREAM, "x": b"tiny"})


class _Flags(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    held: Annotated[bool, fr.Label("Held")]
    share: Annotated[float | None, fr.Label("Share")]


def test_an_xls_workbooks_boolean_cells_read_and_its_error_cells_are_refused() -> None:
    """Each a BOOLERR record, read as a boolean or as an error: the error refused unless a word for none names it."""
    with pytest.raises(ReadError, match=r"^the cell C3 holds the error #DIV/0!, which is no value") as caught:
        fr.Reader(_Flags, fr.Sheet(sheet="S")).rows(_XLWT)
    assert caught.value.row == 3
    reader = fr.Reader(_Flags, fr.Sheet(sheet="S"), null_values=["#DIV/0!", "#N/A"])
    assert reader.rows(_XLWT) == [
        _Flags("a", held=True, share=1.5),
        _Flags("b", held=False, share=None),
        _Flags("c", held=True, share=None),
    ]


@pytest.mark.parametrize(
    "body",
    [workbook({"S": [["a", 1.5], [True, dt.date(2026, 1, 2)]]}), _XLWT, _biff3(_biff_date(46_024.0))],
    ids=[".xlsx", ".xls", "BIFF3"],
)
def test_a_sheets_kinds_are_a_byte_a_cell_compared_as_their_text(body: bytes) -> None:
    """Each grid's kinds an Enum of the Kind values, a byte a cell where they were 16 of text, read as before."""
    read = fx.ReadContext(body=body, null_values=frozenset({"#DIV/0!", "#N/A"}))
    kinds = fr.Sheet().grid(io.BytesIO(body), read).kinds
    assert kinds is not None
    assert set(kinds.dtypes) == {_KIND}
    assert {kind for column in kinds.iter_columns() for kind in column} <= {None, *typing.get_args(fx.Kind.__value__)}
    assert (kinds["0"] == "text").any()


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(compound({"Workbook": _STREAM}), id="in sectors of its own"),
        pytest.param(compound({"Workbook": _RECORDS}), id="in the mini stream"),
        pytest.param(compound({"Workbook": _STREAM, "x": b"tiny"}, shift=12), id="in sectors of 4,096 bytes"),
        pytest.param(compound({"Workbook": _STREAM}, difat=True), id="its FAT listed in a DIFAT sector"),
        pytest.param(compound({"Book": b"Excel 95's", "Workbook": _STREAM}), id="a Book listed before it"),
    ],
)
def test_an_xls_workbook_stream_bounded_is_the_one_calamine_reads(body: bytes) -> None:
    """Found as calamine finds it, the first of Workbook, Book, WORKBOOK and BOOK held: the stream bounded is read."""
    assert xls_bound._Compound(body).workbook() in {_STREAM, _RECORDS}
    assert _grid(body, "S", nulls=frozenset({"#DIV/0!", "#N/A"})).rows() == [
        ("Name", "Held", "Share"),
        ("a", "true", "1.5"),
        ("b", "false", None),
        ("c", "true", None),
    ]


def _big() -> bytes:
    """Return a document whose FAT is two sectors, the second listed nowhere: its workbook stream runs past one."""
    body = compound({"Workbook": _STREAM + bytes(68_000)})
    return with_word(body, 76 + 4, FREE)


@pytest.mark.parametrize(
    ("body", "why"),
    [
        pytest.param(
            _XLWT[:300], "its 300 bytes are no compound document of sectors of 512 or 4,096 bytes", id="short"
        ),
        pytest.param(compound({"Workbook": _STREAM, "x": b"tiny"}, shift=12)[:2048], "its header is cut", id="cut"),
        pytest.param(compound({"Workbook": _STREAM}, shift=12), "its root directory is empty", id="no root"),
        pytest.param(with_word(_OWN, 512 + 4 * 1, 10_000), "its sector 10000 is past its end", id="past its end"),
        pytest.param(with_word(_OWN, 512 + 4 * 1, 1), "its chain of sectors loops at sector 1", id="a loop"),
        pytest.param(_big(), r"its sector \d+ is past its allocation table", id="past the FAT"),
        pytest.param(
            with_word(_OWN, 1024 + 128 + 120, 100),
            "its workbook stream lies in a mini stream it holds none of",
            id="no mini stream",
        ),
        pytest.param(
            with_word(with_word(_TINY, 64, 2), 512 + 4 * 2, 2),
            "its chain of sectors loops at sector 2",
            id="a looping mini FAT, read as the document opens",
        ),
        pytest.param(with_word(_OWN, 76 + 4, 0), "its DIFAT lists the FAT's sector 0 twice$", id="a FAT sector twice"),
    ],
)
def test_a_compound_document_calamine_cannot_read_or_would_loop_in_is_refused(body: bytes, why: str) -> None:
    """Refused before calamine opens it: one calamine refuses or panics on, and a chain that loops.

    calamine may follow a loop without end: a directory's, a DIFAT's, or one over a sector it reads as empty. It reads
    a FAT sector as often as the DIFAT lists it: a 264 KiB body listing one 65,581 times built a FAT of 269 MB.
    """
    with pytest.raises(ReadError, match=f"^the body is not a readable Excel workbook: {why}"):
        _grid(body)


def test_a_compound_documents_looping_difat_or_cut_directory_is_read_as_calamine_reads_it() -> None:
    """A DIFAT sector naming itself the next, refused; a directory's last entry cut short, which calamine drops, read.

    A directory of no whole entry is refused, as calamine finds no root in it.
    """
    difat = compound({"Workbook": _STREAM}, difat=True)
    last = len(difat) // 512 - 2  # the DIFAT sector, the last; its last word names the next
    with pytest.raises(ReadError, match=rf"its DIFAT loops at sector {last}$"):
        _grid(with_word(difat, 512 + 512 * last + 508, last))
    final = len(_OWN) // 512 - 2  # the last sector, the workbook stream's
    assert _grid(with_word(_OWN, 512 + 4 * 1, final)[:-10], "S", nulls=frozenset({"#DIV/0!", "#N/A"})).shape == (4, 3)
    with pytest.raises(ReadError, match=r"its root directory is empty$"):
        _grid(with_word(_OWN, 48, final)[: -(512 - 100)])


# --- A BIFF3 or BIFF4 error cell, refused as an .xlsx one is ---


class _Erred(msgspec.Struct, frozen=True, gc=False):
    when: Annotated[str | None, fr.Label("When")]


def test_a_biff_error_cell_is_refused_as_an_xlsx_or_xls_one_is() -> None:
    """Read by xlrd as its code's text, ``#N/A``: refused as the native core refuses one, unless a word names it."""
    body = _biff3(_record(0x0205, struct.pack("<HHHBB", 1, 0, 0, 0x2A, 1)))
    with pytest.raises(ReadError, match=r"^the cell A2 holds the error #N/A, which is no value") as caught:
        fr.Reader(_Erred, fr.Sheet()).rows(body)
    assert caught.value.row == 2
    xlsx = swapped(
        workbook({"S": [["When"], [1.5]]}), FIRST_SHEET, b'<c r="A2"><v>1.5</v></c>', b'<c r="A2" t="e"><v>#N/A</v></c>'
    )
    with pytest.raises(ReadError, match=f"^{re.escape(str(caught.value))}$"):
        fr.Reader(_Erred, fr.Sheet()).rows(xlsx)
    assert _grid(body, nulls=frozenset({"#N/A"})).rows() == [("When",), (None,)]


# --- A sheet bounded by the caps its reader holds it to ---


@pytest.mark.parametrize(
    ("cells", "columns", "refused"),
    [
        (6, 3, None),
        (5, 3, "spans 2 rows by 3 columns, past the 5 cells and 3 columns"),
        (6, 2, "spans 1 rows by 3 columns, past the 6 cells and 2 columns"),
    ],
    ids=["at the caps", "a cell past the cells", "a column past the columns"],
)
def test_a_sheet_is_held_to_the_caps_its_reader_bounds_it_by(
    cells: int, columns: int, refused: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sheet of 2 rows by 3 columns, under caps of so many cells and columns: ``flatread._excel``'s, passed in."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", cells)
    monkeypatch.setattr(_excel, "_COLUMNS_MAX", columns)
    body = workbook({"S": [["a", "b", "c"], [1, 2, 3]]})
    if refused is None:
        assert _grid(body).shape == (2, 3)
        return
    with pytest.raises(ReadError, match=f"^a sheet of the workbook {refused} a sheet is read to$"):
        _grid(body)


def _wide(width: int) -> bytes:
    """Return a workbook of a header over a row holding a cell in its *width*th column, the cells between empty."""
    letters, at = "", width
    while at:
        at, rest = divmod(at - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return workbooks.cell(workbook({"S": [["Note"], ["x"]]}), f"{letters}2", b"far")


def test_a_sheet_is_held_to_what_a_read_spends_on_a_column() -> None:
    """A few cells far apart span a grid a read spends some 11 KB a filled column on, before any finder reads it.

    A 2 KB workbook spanning 16,384 columns over 2 rows took 212 MiB under ``Header``, 426 MiB under ``Cut``. Its rows,
    each column counted as 704 cells more, are held to 4 cells a byte of the workbook (2^20 for less), as a CSV's
    are, as its cells are read: 1,485 columns over 2 rows read, 1,486 do not, no grid of them built.
    """
    with pytest.raises(RaggedRowError, match=r"^row 2 holds a cell right of the header's last"):
        fr.Reader(_Note, fr.Sheet()).rows(_wide(1485))
    body = _wide(1486)
    message = (
        rf"^a sheet of the workbook spans 2 rows by 1486 columns, past the 1048576 cells a workbook of {len(body)}"
        r" bytes is read to, each column counted as 704 more$"
    )
    for table in (fr.Header(), fr.Cut()):
        with pytest.raises(ReadError, match=message):
            fr.Reader(_Note, fr.Sheet(), table=table).rows(body)


def test_a_document_s_grid_is_held_to_what_a_cut_spends_on_a_column() -> None:
    """A cut spends some 24 KB a column, which it holds a grid of cells to as it holds a text grid: a document's (a
    sheet's span is held to more as it is read). 743 columns over 2 rows it cuts, 744 it does not, naming the row
    holding the grid's last column.
    """

    def grid(width: int) -> fx.Cells:
        cells = {str(at): ["Note" if at == 0 else None, "x" if at in {0, width - 1} else None] for at in range(width)}
        text = pl.DataFrame(cells, schema=dict.fromkeys(cells, pl.String))
        return fx.Cells(text=text, raw=pl.Series("raw", ["Note", "x"]), numbers=pl.Series("number", [1, 2]))

    read = fx.ReadContext(body=b"", columns={})
    with pytest.raises(ReadError, match=r"^row 2 holds a cell past the header \['Note'\]"):
        fr.Cut().find(grid(743), read)
    with pytest.raises(
        ReadError, match=r"^row 2 widens the grid past the 1048576 cells a cut reads of a body of 0 bytes$"
    ) as raised:
        fr.Cut().find(grid(744), read)
    assert raised.value.row == 2


def _naming(strings: Sequence[str], names: Sequence[int]) -> bytes:
    """Return a workbook whose shared strings are *strings* and whose cells ``A1``, ``A2``, ... name each of *names*."""
    rows = "".join(f'<row r="{r}"><c r="A{r}" t="s"><v>{at}</v></c></row>' for r, at in enumerate(names, 1))
    sis = "".join(f"<si><t>{text}</t></si>" for text in strings)
    return _rebuilt({"xl/worksheets/sheet1.xml": _data(rows), "xl/sharedStrings.xml": f"<sst {_MAIN}>{sis}</sst>"})


def _past_text(cell: str, body: bytes) -> str:
    most = max(_native.FEWEST_TEXT, _native.TEXT_A_BYTE * len(body))
    return (
        rf"^the cell {cell} holds text past the {most} bytes the sheets of a workbook of {len(body)} bytes are read to,"
        r" each cell's counted twice \(its row's raw text copies it\)$"
    )


def test_a_sheets_text_is_held_to_what_its_workbook_reads_to_as_its_cells_are_read() -> None:
    """A shared string, held once, is the text of every cell naming it, each held twice, in its column and its row's
    raw text: a small workbook's at most 16 MiB, so 1,024 cells naming one of 8,192 characters read, and the last
    naming one a character longer does not, no grid of them built.
    """
    strings = ["a" * 8_192, "a" * 8_193]
    assert _grid(_naming(strings, [0] * 1_024)).height == 1_024
    body = _naming(strings, [0] * 1_023 + [1])
    with pytest.raises(ReadError, match=_past_text("A1024", body)) as raised:
        _grid(body)
    assert raised.value.row == 1_024


def test_a_small_workbook_naming_a_long_string_on_every_row_is_refused_before_it_holds_it() -> None:
    """105 KB naming one string of 10,000 characters 20,000 times took 384 MiB: refused at the cell its text passes
    256 bytes a byte of the workbook, its 16 MiB floor past.
    """
    body = _naming(["a" * 10_000], [0] * 20_000)
    most = max(_native.FEWEST_TEXT, _native.TEXT_A_BYTE * len(body))
    with pytest.raises(ReadError, match=_past_text(f"A{most // 20_000 + 1}", body)):
        _grid(body)


def test_a_sheet_writing_more_cells_than_the_cap_or_an_xls_past_it_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cell written over and over, more writings than the span holds cells; and an .xls's span: at the cap, read."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", 6)
    written = '<row r="1"><c r="A1"><v>1</v></c></row>'
    assert _grid(_parts(_data(*[written] * 6))).rows() == [("1",)]
    with pytest.raises(ReadError, match=r"^a sheet of the workbook writes more than the 6 cells a sheet is read to$"):
        _grid(_parts(_data(*[written] * 7)))
    monkeypatch.setattr(_excel, "_SPAN_MAX", 12)  # the xlwt sheet's 4 rows by 3 columns
    assert _grid(_XLWT, "S", nulls=frozenset({"#DIV/0!", "#N/A"})).shape == (4, 3)
    monkeypatch.setattr(_excel, "_SPAN_MAX", 11)  # its DIMENSIONS record declares them, before any cell
    with pytest.raises(ReadError, match=r"^a sheet of the workbook declares, in its DIMENSIONS record, 4 rows by 3"):
        _grid(_XLWT, "S")


# --- An Excel 97 sheet spanning past what calamine is let build ---

_XLS = (Path(__file__).parent / "fixtures" / "eia_ngsstats.xls").read_bytes()
_EIA = "ngsstats 2026 (2021-2025)"


def _moved(row: int, column: int) -> bytes:
    """Return the tests' EIA workbook, its first sheet's first number cell moved to sheet *row* and *column*."""
    body = bytearray(_XLS)
    stream = compdoc.CompDoc(bytes(body), logfile=io.StringIO()).get_named_stream("Workbook")
    at, sheets = 0, 0
    while True:
        kind, size = struct.unpack_from("<HH", stream, at)
        sheets += kind == 0x0809
        if sheets == 2 and kind in {0x00FD, 0x0203, 0x027E}:
            break
        at += 4 + size
    cell = stream[at : at + 4 + size]
    place = bytes(body).find(cell)
    body[place + 4 : place + 8] = struct.pack("<HH", row, column)
    return bytes(body)


class _Stat(msgspec.Struct, frozen=True, gc=False):
    date: Annotated[str | None, fr.Label("Report Date")]


@pytest.mark.parametrize(
    ("row", "column", "span"),
    [(65_535, 255, "65535 rows by 256 columns"), (0, 65_535, "by 65536 columns"), (40_000, 254, "by 255 columns")],
)
def test_an_xls_sheet_spanning_past_the_cap_is_refused_before_a_load(row: int, column: int, span: str) -> None:
    with pytest.raises(ReadError, match=f"a sheet of the workbook spans .*{span}, past the 8388608 cells"):
        fr.Reader(_Stat, fr.Sheet(sheet=_EIA), table=fr.Cut()).rows(_moved(row, column))


def test_an_xls_sheet_spanning_under_the_cap_reads() -> None:
    assert _grid(_moved(1_000, 30), _EIA).shape == (1_001, 34)


# --- An Excel 97 workbook's sheets, read for their bound where calamine reads them ---


def _bof(kind: int) -> bytes:
    """Return a BIFF8 BOF record: of a workbook's globals (5), or of a worksheet (0x10)."""
    return _record(0x0809, struct.pack("<HHHHII", 0x0600, kind, 0, 0, 0, 0))


_END = _record(0x000A, b"")


def _globals(*places: int) -> bytes:
    """Return an Excel 97 workbook stream's globals: a BOUNDSHEET for a sheet at each of *places*, named S, T, ..."""
    sheets = (struct.pack("<IBBBB", at, 0, 0, 1, 0) + bytes([ord("S") + n]) for n, at in enumerate(places))
    return _bof(0x0005) + b"".join(_record(0x0085, sheet) for sheet in sheets) + _END


def _laid(places: list[int], *parts: bytes) -> bytes:
    """Return a compound document of an Excel 97 workbook stream: its globals placing sheets at *places*, *parts*."""
    return compound({"Workbook": _globals(*places) + b"".join(parts)})


def _book(*sheets: bytes) -> bytes:
    """Return a compound document of an Excel 97 workbook of *sheets*, each the records between its BOF and its EOF."""
    parts, places, at = [_bof(0x0010) + sheet + _END for sheet in sheets], [], len(_globals(*[0] * len(sheets)))
    for part in parts:
        places.append(at)
        at += len(part)
    return _laid(places, *parts)


def _number(row: int, column: int) -> bytes:
    """Return a NUMBER record of 1 at *row* and *column*."""
    return _record(0x0203, struct.pack("<HHHd", row, column, 0, 1.0))


def _dimensions(first: int, last: int, low: int, high: int, *, wide: bool = True) -> bytes:
    """Return a DIMENSIONS record: rows *first* to before *last*, columns *low* to before *high*; BIFF5's if narrow."""
    return _record(0x0200, struct.pack("<IIHHH" if wide else "<HHHHH", first, last, low, high, 0))


@pytest.mark.parametrize(
    ("dimensions", "refused"),
    [
        pytest.param(_dimensions(0, 2, 0, 3), None, id="at the caps"),
        pytest.param(_dimensions(0, 7, 0, 1), "7 rows by 1 columns, past the 6 cells", id="a cell past"),
        pytest.param(_dimensions(0, 1, 0, 4), "1 rows by 4 columns", id="a column past"),
        pytest.param(_dimensions(0, 7, 0, 1, wide=False), "7 rows by 1 columns", id="BIFF5's 16-bit rows"),
        pytest.param(_dimensions(5, 1, 0, 1), "4294967292 rows by 1 columns", id="its last row before its first"),
        pytest.param(_dimensions(0, 1, 256, 260), "1 rows by 260 columns", id="a first column past 255"),
        pytest.param(_dimensions(0, 3, 9, 3), "3 rows by 3 columns", id="a first column past the last"),
        pytest.param(_dimensions(9, 0, 0, 9), None, id="no last row: one cell"),
    ],
)
def test_a_dimensions_record_is_held_to_the_caps_as_calamine_reads_it(
    dimensions: bytes, refused: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Room calamine reserves for the cells a sheet's DIMENSIONS declares, before it reads one: here caps of 6 and 3."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", 6)
    monkeypatch.setattr(_excel, "_COLUMNS_MAX", 3)
    body = _book(dimensions + _number(0, 0))
    if refused is None:
        assert _grid(body, "S").rows() == [("1",)]
        return
    with pytest.raises(ReadError, match=f"^a sheet of the workbook declares, in its DIMENSIONS record, {refused}"):
        _grid(body, "S")


def test_a_dimensions_record_past_the_cap_or_of_no_size_calamine_reads_is_refused() -> None:
    """One a cell past 2^23 is refused before calamine reserves room for them; one of 12 bytes calamine refuses."""
    with pytest.raises(ReadError, match=r"^a sheet of the workbook declares, in its DIMENSIONS record, 8388609 rows"):
        _grid(_book(_dimensions(0, 2**23 + 1, 0, 1) + _number(0, 0)), "S")
    with pytest.raises(ReadError, match=r"^the body is not a workbook: "):
        _grid(_book(_record(0x0200, bytes(12)) + _number(0, 0)), "S")


def test_a_sheet_is_bounded_where_its_boundsheet_places_it_inside_another_record() -> None:
    """Read from the place its BOUNDSHEET gives, as calamine reads it: reading the records in turn missed it."""
    first, hidden = _bof(0x0010) + _number(0, 0) + _END, _bof(0x0010) + _number(0, 0) + _number(65_535, 255) + _END
    start = len(_globals(0, 0))
    body = _laid([start, start + len(first) + 4], first, _record(0x0001, hidden))
    with pytest.raises(ReadError, match=r"^a sheet of the workbook spans 65536 rows by 256 columns, past the 8388608"):
        _grid(body, "S")


_SHEET = _bof(0x0010) + _number(0, 0) + _END


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_laid([len(_globals(0, 0))] * 2, _SHEET), id="two sheets in one place"),
        pytest.param(_laid([0], _SHEET), id="a sheet in the globals"),
        pytest.param(
            _laid([len(_globals(0, 0)), len(_globals(0, 0)) + len(_SHEET) - 4], _SHEET[:-4], _SHEET),
            id="a sheet with no EOF, running into the next",
        ),
        pytest.param(
            compound({"Workbook": _globals(len(_globals(0)))[:-4] + _SHEET[:-4]}),
            id="globals with no EOF, read on to the stream's end",
        ),
    ],
)
def test_sheets_whose_records_overlap_are_refused(body: bytes) -> None:
    """Records calamine would read twice, building a sheet of them each time: a sheet's records are read once."""
    with pytest.raises(ReadError, match=r"^the workbook's sheets overlap"):
        _grid(body, "S")


def test_a_sheet_ending_the_stream_with_no_eof_reads_and_a_record_cut_short_is_calamines_to_refuse() -> None:
    """Read to the stream's end, as calamine reads it; a record cut short ends calamine's read with an error."""
    start = len(_globals(0))
    assert _grid(_laid([start], _SHEET[:-4]), "S").rows() == [("1",)]
    for body in (_laid([start], _SHEET[:-4] + _number(5, 5)[:-3]), compound({"Workbook": _globals(start)[:-6]})):
        with pytest.raises(ReadError, match=r"^the body is not a workbook: "):
            _grid(body, "S")


def test_an_xls_s_sheets_are_held_to_the_cap_in_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sheet calamine builds as it opens the workbook: two of 2 rows by 2 columns, 8 cells in all."""
    body = _book(*[_number(0, 0) + _number(1, 1)] * 2)
    monkeypatch.setattr(_excel, "_SPAN_MAX", 8)
    assert _grid(body, "S").shape == (2, 2)
    monkeypatch.setattr(_excel, "_SPAN_MAX", 7)
    with pytest.raises(ReadError, match=r"^the workbook's sheets span 8 cells in all, past the 7 cells"):
        _grid(body, "S")


def test_a_formulas_string_is_a_cell_at_the_formula_before_it_or_at_a1(monkeypatch: pytest.MonkeyPatch) -> None:
    """A STRING record's text is at the FORMULA's place before it, as calamine places it, and at A1 before any."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", 35)
    text = _record(0x0207, struct.pack("<HB", 1, 0) + b"x")
    formula = _record(0x0006, struct.pack("<HHH", 5, 5, 0) + bytes([0] * 6 + [0xFF] * 2) + bytes(8))
    assert _grid(_book(formula + text), "S").rows()[-1] == ("x",)
    with pytest.raises(ReadError, match=r"^a sheet of the workbook spans 6 rows by 6 columns, past the 35 cells"):
        _grid(_book(text + _number(5, 5)), "S")


def test_a_mulrk_run_is_read_as_calamine_reads_it_and_one_it_refuses_places_no_more() -> None:
    """Its run is checked against its size in 16-bit arithmetic: one from column 60,000 to column 0 is 5,537 cells."""
    run = _record(0x00BD, struct.pack("<HH", 0, 60_000) + bytes(6 * 5_537) + struct.pack("<H", 0))
    with pytest.raises(ReadError, match=r"^a sheet of the workbook spans 1 rows by 65537 columns, past the"):
        _grid(_book(_number(0, 0) + run), "S")
    with pytest.raises(ReadError, match=r"^the body is not a workbook: "):  # 4 bytes, no last column
        _grid(_book(_record(0x00BD, struct.pack("<HH", 0, 3))), "S")


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(with_word(_OWN, 44, 12), id="more FAT sectors than it holds"),
        pytest.param(with_word(_TINY, 64, 129), id="a mini FAT the DIFAT's count was misread by"),
    ],
)
def test_a_compound_documents_header_counts_calamine_reserves_no_room_by_read(body: bytes) -> None:
    """Room calamine 0.36.1 reserved by its count of FAT sectors and by offset 62's 32 bits, which 0.38 does not."""
    assert _grid(body, "S", nulls=frozenset({"#DIV/0!", "#N/A"})).shape == (4, 3)


def _bound(body: bytes) -> str | None:
    """Return why the .xls *body* is refused before calamine opens it, or ``None``: the bound's own refusal alone."""
    return _excel._native.check_xls(body, _excel._SPAN_MAX, _excel._COLUMNS_MAX)


def _named(name: str) -> bytes:
    """Return a compound document of a workbook stream named *name*: a sheet of a cell at A1, another far from it."""
    sheet = _bof(0x0010) + _number(0, 0) + _number(65_535, 255) + _END
    return compound({name: _globals(len(_globals(0))) + sheet})


@pytest.mark.parametrize("name", ["Workbook", "WORKBOOK", "wOrKbOoK", "book", "BOOK"])
def test_an_xls_workbook_stream_is_found_in_any_case_and_bounded(name: str) -> None:
    """The Workbook stream, else the Book stream, which calamine 0.38 finds in any case: each bounded as it is read."""
    assert (_bound(_named(name)) or "").startswith("a sheet of the workbook spans 65536 rows by 256 columns")


def test_a_sheets_nested_substream_is_none_of_its_cells_and_its_cells_past_it_are() -> None:
    """An embedded chart's records, between a BOF and its EOF in the sheet, which calamine 0.38 skips, reading on."""
    far, near = _bof(0x0020) + _number(65_535, 255) + _END, _bof(0x0020) + _number(1, 1) + _END
    inside = _book(_number(0, 0) + far + _number(3, 3))  # 0.36.1 read the chart's cell far from them, and its EOF last
    assert _grid(inside, "S").shape == (4, 4)
    past = _book(_number(0, 0) + near + _number(65_535, 255))  # 0.36.1 read none past the chart's EOF
    assert (_bound(past) or "").startswith("a sheet of the workbook spans 65536 rows by 256 columns")


def test_a_dimensions_record_of_16_bytes_is_read_as_biff8s() -> None:
    """Read as BIFF8's 14 bytes, its last two ignored, as calamine 0.38 reads it, where 0.36.1 refused it."""
    sixteen = _record(0x0200, struct.pack("<IIHHHH", 0, 2**23 + 1, 0, 1, 0, 0))
    with pytest.raises(ReadError, match=r"^a sheet of the workbook declares, in its DIMENSIONS record, 8388609 rows"):
        _grid(_book(sixteen + _number(0, 0)), "S")


# --- A text cell written as a number, and a word for none the strict load reads as none ---


@pytest.mark.parametrize("text", ["2", "2.5", "-3", "0"])
@pytest.mark.parametrize(
    ("cells", "row", "null_values"),
    [([1], 3, []), ([], 2, []), ([1], 3, ["."])],
    ids=["beside a number", "alone", "the grid"],
)
def test_a_text_cell_written_as_a_number_is_no_number_cell(
    text: str, cells: list[Cell], row: int, null_values: list[str]
) -> None:
    """In an int field too, ``2.5`` among them."""
    message = f"the 'Share' cell '{re.escape(text)}' is not a number cell: row {row}"
    with pytest.raises(ReadError, match=message):
        fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=null_values).rows(_sheet(*cells, text, label="Share"))
    with pytest.raises(ReadError, match=message.replace("Share", "Count")):
        fr.Reader(_Count, fr.Sheet(sheet="S"), null_values=null_values).rows(_sheet(*cells, text))


def test_a_number_text_sheet_reads_a_text_cell_written_as_a_number() -> None:
    assert [row.count for row in fr.Reader(_CountText, _TEXT_NUMBERS).rows(_sheet(1, "2", "-3"))] == [1, 2, -3]


def test_number_cells_beside_words_for_none_and_empty_cells_read() -> None:
    body = _sheet(1, ".", None, 0, label="Share")
    rows = fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=["."]).rows(body)
    assert [row.share for row in rows] == [1.0, None, None, 0.0]


class _Kinds(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str | None, fr.Label("Name")]
    share: Annotated[float | None, fr.Label("Share")]
    held: Annotated[bool | None, fr.Label("Held")]
    day: Annotated[dt.date | None, fr.Label("Day")]


_KIND_ROW: list[Cell] = ["a", 1.5, True, dt.date(2026, 1, 2)]


@pytest.mark.parametrize("word", ["NA", "null", "#N/A", "None", "n/a"])
@pytest.mark.parametrize(
    ("at", "label", "what"),
    [(1, "Share", "number cell"), (2, "Held", "true or false"), (3, "Day", "date written %Y-%m-%d")],
)
def test_a_word_for_none_the_strict_load_reads_as_none_is_a_text_cell(
    word: str, at: int, label: str, what: str
) -> None:
    """Refused as text each field's own rules do not read: no number, no true or false, no date as written."""
    second = list(_KIND_ROW)
    second[at] = word
    body = workbook({"S": [["Name", "Share", "Held", "Day"], _KIND_ROW, second]})
    with pytest.raises(ReadError, match=f"^the '{label}' cell '{re.escape(word)}' is not a {what}: row 3$"):
        fr.Reader(_Kinds, fr.Sheet(sheet="S")).rows(body)
    read = fr.Reader(_Kinds, fr.Sheet(sheet="S"), null_values=[word]).rows(body)[1]
    assert getattr(read, _Kinds.__struct_fields__[at]) is None


def test_a_text_fields_word_for_none_and_an_empty_cell_read_as_written() -> None:
    body = workbook({"S": [["Name", "Share", "Held", "Day"], _KIND_ROW, ["NA", None, None, None]]})
    assert fr.Reader(_Kinds, fr.Sheet(sheet="S")).rows(body)[1] == _Kinds("NA", None, None, None)


class _Spaced(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    note: Annotated[str | None, fr.Label("Note"), fr.AsWritten()]


def test_a_cell_of_spaces_keeps_its_text_and_is_empty_to_a_row_s_rules() -> None:
    """Spaces alone are no value a kind stores: an empty row, no cell past the header, no title's, but for AsWritten."""
    spaced = workbook({"S": [["Name", "Note", "  "], ["a", "x", "  "], ["  ", "  "], ["b", "  "]]})
    with pytest.raises(ReadError, match=r"^row 3 is empty, and a table's rows run to its end$"):
        fr.Reader(_Spaced, fr.Sheet()).rows(spaced)
    assert fr.Reader(_Spaced, fr.Sheet(blank_rows="drop")).rows(spaced) == [_Spaced("a", "x"), _Spaced("b", "  ")]
    titled = workbook({"S": [["Prices", "  "], ["Name", "Note"], ["a", "  "]]})
    assert fr.Reader(_Spaced, fr.Sheet(), table=fr.Titled([re.compile("Prices")])).rows(titled) == [_Spaced("a", "  ")]


class _Pair(msgspec.Struct, frozen=True, gc=False):
    left: Annotated[str | None, fr.Label("Left")]
    right: Annotated[str | None, fr.Label("Right"), fr.AsWritten()]  # read by the finder, not Sheet.typed


def test_a_table_whose_every_column_lacks_a_cell_holds_no_empty_row_for_it() -> None:
    """No column holds a value in every row, and every row holds one in some column: the finder reads each row."""
    body = workbook({"S": [["Left", "Right"], ["a", None], [None, "b"]]})
    assert fr.Reader(_Pair, fr.Sheet()).rows(body) == [_Pair("a", None), _Pair(None, "b")]


# --- An .xlsx's shared strings count, held to the cap before calamine reserves room for them ---

_MAIN = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def _strings(count: str, *, prefix: str = "", before: str = "") -> str:
    """Return a shared strings part of no string counting *count* unique ones, its element prefixed, after *before*."""
    return f'<?xml version="1.0"?>{before}<{prefix}sst {_MAIN} uniqueCount="{count}"></{prefix}sst>'


def _added(parts: dict[str, str], *, folder: str | None = None) -> bytes:
    """Return the one-cell workbook ``x`` with *parts* added, in order; with *folder*, its package's workbook there.

    Under *folder*, the workbook's own parts are written there too, beside ``xl/``'s, and ``_rels/.rels`` names the
    workbook there.
    """
    book, out = workbook({"S": [["x"]]}), io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(book)) as archive, zipfile.ZipFile(out, "w") as patched:
        for name in archive.namelist():
            part = archive.read(name)
            if name == "_rels/.rels" and folder is not None:
                part = part.replace(b'Target="xl/workbook.xml"', f'Target="/{folder}workbook.xml"'.encode())
            patched.writestr(name, part)
            if folder is not None and name.startswith("xl/"):
                patched.writestr(folder + name.removeprefix("xl/"), part)
        for name, part in parts.items():
            patched.writestr(name, part)
    return out.getvalue()


_PAST = r"^the workbook's shared strings part counts 7 strings, past the 6 a workbook is read to$"


@pytest.mark.parametrize(
    ("parts", "refused"),
    [
        pytest.param({"xl/sharedStrings.xml": _strings("6")}, None, id="at the cap"),
        pytest.param({"xl/sharedStrings.xml": _strings("7")}, _PAST, id="one past"),
        pytest.param({"XL\\SHAREDSTRINGS.XML": _strings("7")}, _PAST, id="named in any case, its / a \\"),
        pytest.param(
            {"xl/sharedStrings.xml": _strings("1"), "XL/sharedstrings.xml": _strings("7")},
            _PAST,
            id="the last so named",
        ),
        pytest.param(
            {"XL/sharedstrings.xml": _strings("7"), "xl/sharedStrings.xml": _strings("1")}, None, id="not the first"
        ),
        pytest.param({"xl/sharedStrings.xml": _strings("7", prefix="x:")}, _PAST, id="its local name"),
        pytest.param({"xl/sharedStrings.xml": _strings("0007")}, _PAST, id="its count's leading zeros"),
        pytest.param(
            {"xl/sharedStrings.xml": _strings("1", before='<!-- <sst uniqueCount="7"> -->')}, None, id="a comment"
        ),
        pytest.param({"xl/sharedStrings.xml": _strings("+7")}, None, id="a count calamine does not read"),
        pytest.param({"xl/sharedStrings.xml": f"<sst {_MAIN}></sst>"}, None, id="no count"),
    ],
)
def test_an_xlsx_s_shared_strings_count_is_held_to_the_cap_as_calamine_finds_it(
    parts: dict[str, str], refused: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Room calamine reserves for the strings the part counts, as it opens the workbook: here held to a cap of 6."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", 6)
    body = _added(parts)
    if refused is None:
        assert _grid(body).rows() == [("x",)]
        return
    with pytest.raises(ReadError, match=refused):
        _grid(body)


def test_an_xlsx_s_shared_strings_are_those_of_the_folder_its_package_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The part calamine reads is ``{folder}sharedStrings.xml``: the folder of ``_rels/.rels``' officeDocument."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", 6)
    named = {"xl/sharedStrings.xml": _strings("7"), "book/sharedStrings.xml": _strings("1")}
    assert _grid(_added(named, folder="book/")).rows() == [("x",)]
    named = {"xl/sharedStrings.xml": _strings("1"), "book/sharedStrings.xml": _strings("7")}
    with pytest.raises(ReadError, match=r"^the workbook's shared strings part counts 7 strings"):
        _grid(_added(named, folder="book/"))


def test_an_xlsx_counting_past_the_cap_is_refused_and_a_count_calamine_fails_on_is_its_to_refuse() -> None:
    """A count a string past 2^23 is refused before calamine reserves room for them; one unquoted calamine refuses."""
    with pytest.raises(
        ReadError, match=r"^the workbook's shared strings part counts 8388609 strings, past the 8388608"
    ):
        _grid(_added({"xl/sharedStrings.xml": _strings(str(2**23 + 1))}))
    with pytest.raises(ReadError, match=r"^the body is not a workbook: "):
        _grid(_added({"xl/sharedStrings.xml": f"<sst {_MAIN} uniqueCount=7></sst>"}))


# --- An .xlsx's parts held to the bytes they inflate to, and its shared strings to the strings they hold ---

#: The parts calamine reads of the one-cell workbook as it opens it and reads its sheet, in turn: its theme, whose
#: colors its styles read, among them.
_READ_PARTS = [
    "_rels/.rels",
    "xl/sharedStrings.xml",
    "xl/theme/theme1.xml",
    "xl/styles.xml",
    "xl/_rels/workbook.xml.rels",
    "xl/workbook.xml",
    "xl/worksheets/sheet1.xml",
]
_NO_STRINGS = f"<sst {_MAIN}></sst>"
_THEME = '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:themeElements/></a:theme>'


def _rebuilt(parts: dict[str, str | bytes]) -> bytes:
    """Return the one-cell workbook ``x`` with *parts* in place of its own, or past them, deflated as its own are."""
    book, out = workbook({"S": [["x"]]}), io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(book)) as archive, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as patched:
        names = archive.namelist()
        for name in names:
            patched.writestr(name, parts.get(name, archive.read(name)))
        for name, part in parts.items():
            if name not in names:
                patched.writestr(name, part)
    return out.getvalue()


def _declared(body: bytes, name: str, size: int) -> bytes:
    """Return the zip *body* declaring its member *name* *size* bytes inflated, in its local and central headers."""
    patched = bytearray(body)
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        struct.pack_into("<I", patched, archive.getinfo(name).header_offset + 22, size)
    at = 0
    while (at := body.find(b"PK\x01\x02", at)) >= 0:
        length = struct.unpack_from("<H", body, at + 28)[0]
        if body[at + 46 : at + 46 + length] == name.encode():
            struct.pack_into("<I", patched, at + 24, size)
        at += 4
    return bytes(patched)


@pytest.mark.parametrize("name", _READ_PARTS)
def test_each_part_calamine_reads_of_an_xlsx_is_held_to_the_bytes_it_inflates_to(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Here 10,000 bytes, as its zip declares them: a part inflating to them reads, one a byte past is refused."""
    monkeypatch.setattr(_excel, "_INFLATED_MAX", 10_000)
    parts: dict[str, str | bytes] = {"xl/sharedStrings.xml": _NO_STRINGS, "xl/theme/theme1.xml": _THEME}
    with zipfile.ZipFile(io.BytesIO(_rebuilt(parts))) as archive:
        own = archive.read(name)
    assert _grid(_rebuilt({**parts, name: own.ljust(10_000)})).rows() == [("x",)]
    refused = f"^the workbook's part '{name}' inflates to 10001 bytes, past the 10000 a part is read to$"
    with pytest.raises(ReadError, match=refused):
        _grid(_rebuilt({**parts, name: own.ljust(10_001)}))


def test_a_part_inflating_past_the_size_its_zip_declares_is_refused_by_calamines_zip_reader() -> None:
    """Zip 9 holds a part to the size its zip declares, failing a read past it: 100 bytes declared here, of 200,000."""
    sheet = "xl/worksheets/sheet1.xml"
    with zipfile.ZipFile(io.BytesIO(_rebuilt({}))) as archive:
        own = archive.read(sheet)
    body = _declared(_rebuilt({sheet: own.ljust(200_000)}), sheet, 100)
    with pytest.raises(ReadError, match=r"sheet will not load: .*File is larger than its declared uncompressed size$"):
        _grid(body)


_HELD = r"^the workbook's shared strings part holds more than the 6 strings a workbook is read to$"


@pytest.mark.parametrize(
    ("strings", "refused"),
    [
        pytest.param(f"<sst {_MAIN}>{'<si/>' * 6}</sst>", None, id="at the cap"),
        pytest.param(f"<sst {_MAIN}>{'<si/>' * 7}</sst>", _HELD, id="one past"),
        pytest.param(f"<sst {_MAIN}>{'<si><t>a</t></si>' * 7}</sst>", _HELD, id="of text"),
        pytest.param(f'<x:sst xmlns:x="{_MAIN[7:-1]}">{"<x:si/>" * 7}</x:sst>', _HELD, id="prefixed"),
        pytest.param(f"<sst {_MAIN}>{'<si/>' * 6}<!-- <si/> --></sst>", _HELD, id="a comment's, counted too"),
    ],
)
def test_the_shared_strings_an_xlsx_holds_are_held_to_the_cap_whatever_it_counts(
    strings: str, refused: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each a string calamine builds as it opens the workbook, counted as its part inflates: here held to 6."""
    monkeypatch.setattr(_excel, "_SPAN_MAX", 6)
    body = _rebuilt({"xl/sharedStrings.xml": strings})
    if refused is None:
        assert _grid(body).rows() == [("x",)]
        return
    with pytest.raises(ReadError, match=refused):
        _grid(body)


def test_a_bomb_of_empty_shared_strings_is_refused_before_calamine_builds_them() -> None:
    """2^23 and one empty strings, 42 MB inflated from some 40 KB, their part counting none of them."""
    body = _rebuilt({"xl/sharedStrings.xml": f"<sst {_MAIN}>{'<si/>' * (2**23 + 1)}</sst>"})
    with pytest.raises(ReadError, match=r"^the workbook's shared strings part holds more than the 8388608 strings"):
        _grid(body)


# --- A sparse .xlsx refused before calamine builds its grid ---


def _parts(sheet: str, *, path: str = "xl/worksheets/sheet1.xml", target: str = "worksheets/sheet1.xml") -> bytes:
    """Return an xlsx of one sheet ``S``: worksheet XML *sheet*, its part at *path*, its relationship's *target*."""
    book = workbook({"S": [["x"]]})
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(book)) as archive, zipfile.ZipFile(out, "w") as patched:
        for member in archive.namelist():
            name, part = member, archive.read(member)
            if member == "xl/worksheets/sheet1.xml":
                name, part = path, sheet.encode()
            elif member == "xl/_rels/workbook.xml.rels":
                part = part.replace(b'Target="worksheets/sheet1.xml"', f'Target="{target}"'.encode())
            patched.writestr(name, part)
    return out.getvalue()


_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def _data(*rows: str) -> str:
    return f'<?xml version="1.0"?><worksheet {_NS}><sheetData>{"".join(rows)}</sheetData></worksheet>'


_A1 = '<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c></row>'
_TEN = "".join('<c t="n"><v>1</v></c>' for _ in range(10))


@pytest.mark.parametrize(
    ("sheet", "span"),
    [
        pytest.param(_data(_A1, '<row r="2"><c r="J1000000"><v>1</v></c></row>'), "1000000 rows by 10", id="far"),
        pytest.param(_data(_A1, '<row r="2"><c r="ZZZZ1"><v>1</v></c></row>'), "1 rows by 475254", id="wide"),
        pytest.param(_data('<row r="2"><c r="J1000000"><v>1</v></c></row>', _A1), "1000000 rows by 10", id="unsorted"),
        pytest.param(_data(_A1, '<row r="2"><c t="n" r="J1000000"><v>1</v></c></row>'), "1000000", id="r after t"),
        pytest.param(_data(_A1, "<row r='2'><c r='J1000000'><v>1</v></c></row>"), "1000000", id="single quotes"),
        pytest.param(_data(_A1, '<row r="2"><c\n r = "J1000000"><v>1</v></c></row>'), "1000000", id="spaced"),
        pytest.param(_data(_A1, '<row r="2"><c r="j1000000"><v>1</v></c></row>'), "1000000", id="lower case"),
        pytest.param(_data(_A1, '<row r="2"><c r="A2" r="J1000000"><v>1</v></c></row>'), "1000000", id="a second r"),
        pytest.param(_data(_A1, '<row r="2"><c r="A2"r="J1000000"><v>1</v></c></row>'), "1000000", id="a glued r"),
        pytest.param(
            _data(_A1, '<row r="2"><c r="AA2"><v>1</v></c></row>', '<row r="400000"><c r="A400000"><v>1</v></c></row>'),
            "400000 rows by 27",
            id="past Z and far down",
        ),
        pytest.param(_data(_A1, '<row r="2"><c s=">" r="J1000000"><v>1</v></c></row>'), "1000000", id="> in a value"),
        # Held first to what a read spends on a column: 704 cells each, at 4 cells a byte of the workbook (2^20 here).
        pytest.param(
            _data(_A1, f'<row r="900000">{_TEN}</row>'),
            "900000 rows by 2 columns, past the 1048576 cells a workbook",
            id="cells without r",
        ),
        pytest.param(
            _data(_A1, '<row r="899999"/>', f"<row>{_TEN}</row>"),
            "900000 rows by 2 columns, past the 1048576 cells a workbook",
            id="row after r",
        ),
        pytest.param(
            _data(f"<row>{'<c><v>1</v></c>' * 16_385}</row>"),
            "1 rows by 1488 columns, past the 1048576 cells a workbook",
            id="a long row",
        ),
        pytest.param(
            '<x:worksheet xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><x:sheetData>'
            '<x:row r="1"><x:c r="A1"><x:v>1</x:v></x:c><x:c r="J1000000"><x:v>1</x:v></x:c></x:row>'
            "</x:sheetData></x:worksheet>",
            "1000000 rows by 10",
            id="prefixed",
        ),
    ],
)
def test_a_sheet_spanning_past_the_cap_is_refused_before_a_load(sheet: str, span: str) -> None:
    """Refused as its cells are read, the span they make found past the cap, before any grid of it is built."""
    with pytest.raises(ReadError, match=f"a sheet of the workbook spans {span}"):
        fr.Reader(_Note, fr.Sheet(sheet="S")).rows(_parts(sheet))


@pytest.mark.parametrize(
    ("cell", "row", "past"),
    [
        ("XFD1", 1, False),
        ("XFE1", 1, True),
        ("UVXWK1", 1, True),  # column 10,000,000, by which the grid's columns were sized: 380 MiB
        ("A1048576", 1_048_576, False),
        ("A1048577", 1_048_577, True),
    ],
)
def test_a_cell_past_excels_last_row_or_column_is_refused(cell: str, row: int, *, past: bool) -> None:
    """No workbook holds a cell past ``XFD1048576``, the last of Excel's 1,048,576 rows by 16,384 columns.

    A cell on the last row spans every row: its workbook holds 300 KB beside the sheet, so the span is within the bound
    a sheet's rows and columns are held to against the workbook's bytes, past which the cell is refused first.
    """
    body = _parts(_data(f'<row r="{row}"><c r="{cell}"><v>1</v></c></row>'))
    if not past:
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(body)) as archive, zipfile.ZipFile(out, "w") as padded:
            for member in archive.namelist():
                padded.writestr(member, archive.read(member), compress_type=zipfile.ZIP_DEFLATED)
            padded.writestr("xl/media/padding.bin", bytes(300_000))  # stored, so 300 KB of it: read by nothing
        body = out.getvalue()
        assert _grid(body).shape == (row, 1)
        return
    message = f"^the cell {cell} lies past Excel's sheet of 1048576 rows by 16384 columns, where no workbook holds one$"
    with pytest.raises(ReadError, match=message) as raised:
        _grid(body)
    assert raised.value.row == row


@pytest.mark.parametrize(
    "sheet",
    [
        pytest.param(
            _data(_A1, '<row r="2"><c r="AA2"/></row>', '<row r="400000"><c r="J400000" s="1"/></row>'),
            id="empty cells",
        ),
        pytest.param(
            f'<?xml version="1.0"?><worksheet {_NS}><dimension ref="A1:XFD1048576"/>'
            f"<sheetData>{_A1}</sheetData></worksheet>",
            id="a declared span",
        ),
    ],
)
def test_a_span_no_cell_holds_a_value_of_is_no_grid(sheet: str) -> None:
    """A cell written empty (``<c r="AA2"/>``), or a span the sheet declares, holds no cell: the grid is the cells'.

    The old reader's scan bounded a sheet by its every cell reference, an empty one's too, and refused this first sheet
    as 400,000 rows by 27; calamine reads no value in an empty cell, so nothing is built for it.
    """
    assert _grid(_parts(sheet)).shape == (1, 1)


@pytest.mark.parametrize(
    ("path", "target"),
    [("elsewhere/sheet.xml", "/elsewhere/sheet.xml"), ("xl/Worksheets/SHEET1.xml", "worksheets/sheet1.xml")],
    ids=["from the root", "another case"],
)
def test_a_sheet_part_is_found_as_calamine_finds_it(path: str, target: str) -> None:
    sheet = _data(_A1, '<row r="2"><c r="J1000000"><v>1</v></c></row>')
    with pytest.raises(ReadError, match="spans 1000000 rows by 10 columns"):
        fr.Reader(_Note, fr.Sheet(sheet="S")).rows(_parts(sheet, path=path, target=target))


@pytest.mark.parametrize(
    "sheet",
    [
        pytest.param(_data(_A1, '<row r="150000"><c r="A150000" t="inlineStr"><is><t>y</t></is></c></row>'), id="tall"),
        pytest.param(_data('<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c><c r="AD1"/></row>'), id="wide"),
        pytest.param(_data('<row><c t="inlineStr"><is><t>x</t></is></c></row>', "<row/>" * 3), id="without r"),
    ],
)
def test_a_sheet_spanning_under_the_cap_reads(sheet: str) -> None:
    assert _grid(_parts(sheet))["0"][0] == "x"


def _beside_a_far_sheet(far: str) -> bytes:
    """Return an xlsx of a sheet ``S`` of one cell and a sheet *far* spanning past the cap."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(workbook({"S": [["x"]], far: [["x"]]}))) as archive,
        zipfile.ZipFile(out, "w") as patched,
    ):
        for member in archive.namelist():
            far_part = _data(_A1, '<row r="2"><c r="J1000000"><v>1</v></c></row>').encode()
            patched.writestr(member, far_part if member == "xl/worksheets/sheet2.xml" else archive.read(member))
    return out.getvalue()


@pytest.mark.parametrize("far", ["Far", "A & B <C>"], ids=["plain", "its name escaped"])
def test_only_a_sheet_read_is_bounded(far: str) -> None:
    """Each sheet is bounded as it is read, so a workbook's other sheet spanning past the cap is no sheet's matter."""
    body = _beside_a_far_sheet(far)
    assert _grid(body, "S")["0"][0] == "x"
    with pytest.raises(ReadError, match="spans 1000000 rows by 10 columns"):
        _grid(body, far)


def test_a_sheet_read_by_its_place_is_bounded_as_it_is_read() -> None:
    body = _beside_a_far_sheet("Far")
    assert fr.Sheet(sheet=0).grid(io.BytesIO(body), fx.ReadContext(body=body)).text["0"][0] == "x"
    with pytest.raises(ReadError, match="spans 1000000 rows by 10 columns"):
        fr.Sheet(sheet=1).grid(io.BytesIO(body), fx.ReadContext(body=body))


class _Measure(msgspec.Struct, frozen=True, gc=False):
    value: Annotated[float | None, fr.Label("V")]


_V1 = '<row r="1"><c r="A1" t="inlineStr"><is><t>V</t></is></c></row>'


@pytest.mark.parametrize(
    "cell",
    [
        pytest.param('<c r="A2" t="str"><f>"2"</f><v>2</v></c>', id="a formula's text"),
        pytest.param("<c r=\"A2\" t = 'str'><v>2</v></c>", id="quoted and spaced otherwise"),
        pytest.param('<c r="A2" s=">" t="str"><v>2</v></c>', id="after a > in a value"),
        pytest.param('<c r="A2"t="str"><v>2</v></c>', id="glued to the reference"),
        pytest.param('<c r="a2" t="str"><v>2</v></c>', id="a lower-case reference"),
        pytest.param('<c r="A2" t="n" t="str"><v>2</v></c>', id="a second t"),
    ],
)
def test_a_number_fields_text_cell_is_told_however_the_part_writes_it(cell: str) -> None:
    """Told by its kind, as calamine reads it."""
    with pytest.raises(ReadError, match=r"the 'V' cell '2' is not a number cell: row 2"):
        fr.Reader(_Measure, fr.Sheet(sheet="S"), null_values=["."]).rows(_parts(_data(_V1, f'<row r="2">{cell}</row>')))


@pytest.mark.parametrize(
    "cell",
    [
        pytest.param('<c r="A2"><v>2</v></c>', id="no t"),
        pytest.param('<c r="A2" t="n"><v>2</v></c>', id="t n"),
        pytest.param('<c r="A2" x:t="str" xmlns:x="u"><v>2</v></c>', id="a prefixed t"),
    ],
)
def test_a_number_cell_is_told_however_the_part_writes_it(cell: str) -> None:
    sheet = _data(_V1, f'<row r="2">{cell}</row>')
    assert fr.Reader(_Measure, fr.Sheet(sheet="S"), null_values=["."]).rows(_parts(sheet)) == [_Measure(2.0)]


@pytest.mark.parametrize(
    ("first", "last", "reads"),
    [
        ('<c r="A2" t="str"><v>2</v></c>', '<c r="A2"><v>2.5</v></c>', [_Measure(2.5)]),
        ('<c r="A2"><v>2.5</v></c>', '<c r="A2" t="str"><v>2</v></c>', None),
    ],
    ids=["text, then a number", "a number, then text"],
)
def test_a_cell_written_twice_is_its_last_writing_as_calamine_keeps(
    first: str, last: str, reads: list[_Measure] | None
) -> None:
    body = _parts(_data(_V1, f'<row r="2">{first}</row>', f'<row r="2">{last}</row>'))
    reader = fr.Reader(_Measure, fr.Sheet(sheet="S"), null_values=["."])
    if reads is None:
        with pytest.raises(ReadError, match=r"the 'V' cell '2' is not a number cell: row 2"):
            reader.rows(body)
    else:
        assert reader.rows(body) == reads


def test_a_zip_that_will_not_open_is_refused() -> None:
    with pytest.raises(ReadError, match="the body is a workbook's zip that will not open"):
        fr.Reader(_Note, fr.Sheet(sheet="S")).rows(b"PK\x03\x04 cut")


class _Total(msgspec.Struct, frozen=True, gc=False):
    key: Annotated[str, fr.Label("K")]
    total: Annotated[float | None, fr.Label("Total")]


class _RequiredTotal(msgspec.Struct, frozen=True, gc=False):
    key: Annotated[str, fr.Label("K")]
    total: Annotated[float, fr.Label("Total")]


@pytest.mark.parametrize("row", [_Total, _RequiredTotal])
@pytest.mark.parametrize("word", ["n/a", "N/A", "NA", "null", "NULL", "None", "#N/A"])
def test_a_word_for_none_in_a_number_field_is_its_text_cell(row: type[msgspec.Struct], word: str) -> None:
    """A text cell of a word for none (fastexcel's strict load read these as none), refused: no reader names it."""
    body = workbook({"S": [["K", "Total"], ["a", 1.5], ["b", word]]})
    with pytest.raises(ReadError, match=f"^the 'Total' cell '{re.escape(word)}' is not a number cell: row 3$"):
        fr.Reader(row, fr.Sheet(sheet="S")).rows(body)


def test_an_error_no_workbooks_failure_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    """A workbook's failure to open is a ReadError (a ValueError of the native core's); any other error passes."""

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(_excel._native, "Workbook", broken)
    with pytest.raises(RuntimeError):
        fr.Reader(_Row, fr.Sheet(sheet="Data")).rows(_BOOK)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param(_XLS[:8] + b"\x00" * 600, "not a readable Excel workbook", id="corrupt compound document"),
        pytest.param(
            _XLS.replace("Workbook".encode("utf-16-le"), "Xorkbook".encode("utf-16-le")),
            "not a workbook",
            id="no workbook stream",
        ),
        pytest.param(_zip("a.txt", b"x"), "no .xlsx workbook", id="a zip of no workbook"),
    ],
)
def test_a_body_whose_span_cannot_be_read_is_refused(body: bytes, message: str) -> None:
    with pytest.raises(ReadError, match=message):
        _grid(body)


def test_a_found_table_refuses_a_workbook_of_no_sheet() -> None:
    """Refused, naming the sheets the workbook holds: none."""
    body = _parts(_data(_A1))
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(body)) as archive, zipfile.ZipFile(out, "w") as patched:
        for name in archive.namelist():
            part = archive.read(name)
            patched.writestr(
                name, re.sub(rb"<sheets>.*</sheets>", b"<sheets/>", part) if name == "xl/workbook.xml" else part
            )
    with pytest.raises(UnknownLayoutError, match=r"^the workbook holds the sheets \[\], not a sheet 0 \(from 0\)$"):
        fr.Reader(_Note, fr.Sheet(sheet=0), table=fr.Found(key="note")).rows(out.getvalue())


@pytest.mark.parametrize(
    "parts",
    [
        {"content.xml": b"<office:document-content/>", "mimetype": b"application/vnd.oasis.opendocument.spreadsheet"},
        {"xl/workbook.bin": b"\x83\x01\x00", "[Content_Types].xml": b"<Types/>"},
        {"x.csv": b"a\n1\n"},
    ],
    ids=["ods", "xlsb", "a zip of no workbook"],
)
def test_a_zip_that_is_no_xlsx_is_refused_before_a_load(parts: dict[str, bytes]) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    with pytest.raises(
        ReadError, match=r"^the body is a zip but no \.xlsx workbook \(an \.xlsb or \.ods is not read\)"
    ):
        fr.Reader(_Count, fr.Sheet(sheet="S")).rows(out.getvalue())


def _first_listed_twice(body: bytes) -> bytes:
    """Return the zip *body* with its central directory listing its first member twice."""
    start, end = body.find(b"PK\x01\x02"), body.find(b"PK\x05\x06")
    second = body.find(b"PK\x01\x02", start + 4)
    entry = body[start : second if second != -1 else end]
    tail = bytearray(body[end:])
    entries, _, size, _ = struct.unpack_from("<HHII", tail, 8)
    struct.pack_into("<HHII", tail, 8, entries + 1, entries + 1, size + len(entry), start)
    return body[:start] + entry + body[start:end] + bytes(tail)


def test_a_workbook_whose_zip_lists_a_name_twice_raises() -> None:
    body = _first_listed_twice(_sheet(1))
    first = zipfile.ZipFile(io.BytesIO(body)).namelist()[0]
    with pytest.raises(ReadError, match=rf"^the zip lists {re.escape(repr(first))} more than once$"):
        fr.Reader(_Count, fr.Sheet(sheet="S")).rows(body)


# --- How often a read opens the workbook and reads its sheet ---


class _Item(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int, fr.Label("Count")]


class _ItemText(msgspec.Struct, frozen=True, gc=False):
    """An item whose count a sheet may store as text (``NumberText``)."""

    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int, fr.Label("Count"), fr.NumberText()]


class _WrittenItem(msgspec.Struct, frozen=True, gc=False):
    """An item whose name may be a number cell, which a text field reads only as written."""

    name: Annotated[str, fr.Label("Name"), fr.AsWritten()]
    count: Annotated[int, fr.Label("Count")]


class _Dated(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, fr.Label("Day")]
    value: Annotated[float, fr.Label("Value")]


class _Answer(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, fr.Label("")]
    question: str
    answer: str
    share: float


class _Year(msgspec.Struct, frozen=True, gc=False):
    year: int
    name: Annotated[str, fr.Label("Name")]


class _Stated(msgspec.Struct, frozen=True, gc=False):
    """A date stated over the table, in column ``C``, which no column of the table is, and a code in ``A1``."""

    code: Annotated[str, fr.Cell("A1")]
    as_of: Annotated[dt.date, fr.Cell("C1")]
    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int, fr.Label("Count")]


class _Over(msgspec.Struct, frozen=True, gc=False):
    """A date stated over a column of whole numbers."""

    as_of: Annotated[dt.date, fr.Cell("B1")]
    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int, fr.Label("Count")]


class _Twice(msgspec.Struct, frozen=True, gc=False):
    """A date and a time of day stated over one column of whole numbers."""

    as_of: Annotated[dt.date, fr.Cell("B1")]
    at: Annotated[dt.time, fr.Cell("B2")]
    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int, fr.Label("Count")]


def _unreferenced(body: bytes) -> bytes:
    """Return the workbook *body* with its sheets' cells written without a reference, each placed after the last."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(body)) as archive, zipfile.ZipFile(out, "w") as written:
        for name in archive.namelist():
            part = archive.read(name)
            written.writestr(name, re.sub(rb'<c r="[A-Z]+[0-9]+"', b"<c", part) if "worksheets/" in name else part)
    return out.getvalue()


_LOADS_DAY = dt.date(2026, 1, 2)
_TABLE = [["Name", "Count"], ["a", 1]]
_GROUPS = fr.Long(
    keys=re.compile(r"(?P<question>[^\x1f]+)\x1f(?P<answer>.+)"),
    key_count=2,
    empty_cells="drop",
    spacers=True,
    scattered=True,
)
_READS: list[tuple[str, fr.Reader[typing.Any], bytes, int, int]] = [
    ("a header and its rows", fr.Reader(_Item, fr.Sheet(sheet="S")), workbook({"S": _TABLE}), 1, 1),
    (
        "a header and its rows, dated",
        fr.Reader(_Dated, fr.Sheet(sheet="S")),
        workbook({"S": [["Day", "Value"], [_LOADS_DAY, 1.5], [dt.time(9, 30), 2.5]]}),
        1,
        1,
    ),
    (
        "a header and its rows, dated in text",
        fr.Reader(_Dated, fr.Sheet(sheet="S")),
        workbook({"S": [["Day", "Value"], ["2026-01-02", 1.5]]}),
        1,
        1,
    ),
    (
        "a header and its rows, dated on day 59",
        fr.Reader(_Dated, fr.Sheet(sheet="S")),
        # Serial 59, Excel's 1900-02-28: the support's serial for a day before March 1900 is Excel's for the next day.
        workbook({"S": [["Day", "Value"], [dt.date(1900, 2, 27), 1.5]]}),
        1,
        1,
    ),
    (
        "a column of mixed kinds",
        fr.Reader(_WrittenItem, fr.Sheet(sheet="S")),
        workbook({"S": [*_TABLE, [2, 3]]}),
        1,
        1,
    ),
    ("words for none", fr.Reader(_Item, fr.Sheet(sheet="S"), null_values=["."]), workbook({"S": _TABLE}), 1, 1),
    (
        "Beside",
        fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Beside()),
        workbook({"S": [["Name", "Count", "x"], ["a", 1, "y"]]}),
        1,
        1,
    ),
    ("Noted", fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Noted()), workbook({"S": [*_TABLE, ["Source: x"]]}), 1, 1),
    (
        "Noted, ending undated",
        fr.Reader(_Dated, fr.Sheet(sheet="S"), table=fr.Noted(ends="undated")),
        workbook({"S": [["Day", "Value"], [_LOADS_DAY, 1.5], ["note"]]}),
        1,
        1,
    ),
    (
        "Padded",
        fr.Reader(_Item, fr.Sheet(sheet="S"), cells=[fr.Padded()]),
        workbook({"S": [["Name", "Count"], [" a", 1]]}),
        1,
        1,
    ),
    (
        "text numbers",
        fr.Reader(_ItemText, fr.Sheet(sheet="S")),
        workbook({"S": [["Name", "Count"], ["a", "1"]]}),
        1,
        1,
    ),
    (
        "a stripped header",
        fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Header(strip=True)),
        workbook({"S": _TABLE}),
        1,
        1,
    ),
    (
        "Titled",
        fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Titled([re.compile("Title")])),
        workbook({"S": [["Title"], *_TABLE]}),
        1,
        1,
    ),
    (
        "Preamble",
        fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Preamble()),
        workbook({"S": [["banner"], ["link"], *_TABLE]}),
        1,
        1,
    ),
    ("the one sheet", fr.Reader(_Item, fr.Sheet()), workbook({"Any name": _TABLE}), 1, 1),
    (
        "groups over a header, read long",
        fr.Reader(_Answer, fr.Sheet(sheet="S"), table=fr.Cut(header_row=2, above=1), shape=_GROUPS),
        workbook({"S": [["a link", "One", None, "Two"], [None, "a", "b", "a"], [_LOADS_DAY, 1, None, 3]]}),
        1,
        1,
    ),
    (
        "every sheet, three",
        fr.Reader(_Year, fr.Sheet(sheet=re.compile(r"(?P<year>\d{4})"), every=True)),
        workbook({"2024": [["Name"], ["a"]], "2025": [["Name"], ["b"]], "2026": [["Name"], ["c"]]}),
        1,
        3,
    ),
    (
        "Cell fields",
        fr.Reader(_Stated, fr.Sheet(sheet="S"), table=fr.Header(header_row=2)),
        workbook({"S": [["x", None, _LOADS_DAY], *_TABLE]}),
        1,
        1,
    ),
    (
        "a date Cell over a column of numbers",
        fr.Reader(_Over, fr.Sheet(sheet="S"), table=fr.Header(header_row=2)),
        workbook({"S": [[None, _LOADS_DAY], *_TABLE]}),
        1,
        1,
    ),
    (
        "a date and a time Cell over one column of numbers",
        fr.Reader(_Twice, fr.Sheet(sheet="S"), table=fr.Header(header_row=3)),
        workbook({"S": [[None, _LOADS_DAY], [None, dt.time(9, 30)], *_TABLE]}),
        1,
        1,
    ),
    ("Cut", fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Cut()), workbook({"S": _TABLE}), 1, 1),
    (
        "cells without references",
        fr.Reader(_Item, fr.Sheet(sheet="S"), cells=[fr.Padded()]),
        _unreferenced(workbook({"S": _TABLE})),
        1,
        1,
    ),
]


class _Counted:
    """A workbook that counts its sheets read, as the native core reads each: in one parse."""

    def __init__(self, calls: list[str], book: _excel._native.Workbook) -> None:
        calls.append("open")
        self._calls, self._book = calls, book

    @property
    def sheet_names(self) -> list[str]:
        return self._book.sheet_names

    def read(self, name: str, nulls: list[str], cells: int, columns: int) -> object:
        self._calls.append("read")
        return self._book.read(name, nulls, cells, columns)


@pytest.mark.parametrize(
    ("reader", "body", "opens", "reads"), [read[1:] for read in _READS], ids=[read[0] for read in _READS]
)
def test_how_often_a_read_opens_the_workbook_and_reads_a_sheet(
    reader: fr.Reader[typing.Any], body: bytes, opens: int, reads: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every read opens the workbook once and reads each sheet it reads once, every cell's kind and value in one parse.

    A typed read that is unsure, or a finder that is no header, reads that one grid: fastexcel loaded a sheet three
    times for its grid, four with a column of moments, five with a moment on day 59 or 60, and once more first for a
    typed read. A workbook read sheet by sheet opens once, each sheet read once.
    """
    calls: list[str] = []
    opened = _excel._native.Workbook
    monkeypatch.setattr(_excel._native, "Workbook", lambda *opening: _Counted(calls, opened(*opening)))
    assert reader.rows(body)
    assert collections.Counter(calls) == {"open": opens, "read": reads}


# --- A workbook read sheet by sheet ---


def test_a_sheet_read_sheet_by_sheet_keeps_its_errors_kind() -> None:
    """Its error names the sheet as its member (``ReadError.member``)."""
    reader = fr.Reader(_Year, fr.Sheet(sheet=re.compile(r"Report (?P<year>\d{4})"), every=True))
    with pytest.raises(UnknownLayoutError, match=r"^the header \['Other'\] is not \['Name'\]$") as caught:
        reader.rows(workbook({"Report 2025": [["Name"], ["a"]], "Report 2026": [["Other"], ["b"]]}))
    assert caught.value.member == "Report 2026"


def test_a_workbooks_sheets_read_sheet_by_sheet_are_held_to_the_cap_in_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each sheet's grid is built as it is read: three of 2 rows by 1 column, 6 cells in all, as an .xls's are held.

    Eighty sheets of two cells 2^23 rows apart, each at the cap, took 15 s and 4 GB from a 25 KiB body.
    """
    reader = fr.Reader(_Year, fr.Sheet(sheet=re.compile(r"(?P<year>\d{4})"), every=True))
    body = workbook({"2024": [["Name"], ["a"]], "2025": [["Name"], ["b"]], "2026": [["Name"], ["c"]]})
    monkeypatch.setattr(_excel, "_SPAN_MAX", 6)
    assert [row.name for row in reader.rows(body)] == ["a", "b", "c"]
    monkeypatch.setattr(_excel, "_SPAN_MAX", 5)
    message = r"^the workbook's sheets span more than the 5 cells its sheets are read to, in all$"
    with pytest.raises(ReadError, match=message) as caught:
        reader.rows(body)
    assert caught.value.member == "2026"


# --- BIFF bodies, each error named by the sheet's row ---


def test_a_biff_sheet_names_the_sheet_row() -> None:
    """An error names the sheet's own row, an empty row above it counted.

    An empty row inside the table is refused unless the sheet drops it, and a text cell is no number cell.
    """

    def record(kind: int, row: int, column: int, value: bytes) -> bytes:
        body = struct.pack("<HHH", row, column, 0) + value
        return struct.pack("<HH", kind, len(body)) + body

    def text(row: int, column: int, label: str) -> bytes:
        return record(0x0204, row, column, struct.pack("<H", len(label)) + label.encode("latin-1"))

    # A BIFF3 worksheet: its BOF, a header, row 2, row 3 empty, row 4 holding text in the whole-number column.
    cells = [text(0, 0, "Name"), text(0, 1, "N"), text(1, 0, "a"), record(0x0203, 1, 1, struct.pack("<d", 1))]
    bof = struct.pack("<HH", 0x0209, 6) + struct.pack("<HHH", 0, 0x10, 0)
    body = bof + b"".join([*cells, text(3, 0, "b"), text(3, 1, "x")]) + struct.pack("<HH", 0x000A, 0)
    with pytest.raises(ReadError, match=r"^row 3 is empty, and a table's rows run to its end$"):
        fr.Reader(_Row, fr.Sheet()).rows(body)
    with pytest.raises(ReadError, match=r"^the 'N' cell 'x' is not a number cell: row 4$"):
        fr.Reader(_Row, fr.Sheet(blank_rows="drop")).rows(body)


def test_a_biff_body_xlrd_cannot_read_is_refused() -> None:
    """A BIFF3 workbook cut inside its last record, which xlrd cannot read: refused."""
    with pytest.raises(ReadError, match=r"^the body is not a readable BIFF3 or BIFF4 workbook: "):
        fr.Reader(_When, fr.Sheet()).rows(_biff3(_biff_date(59.0))[:-7])
