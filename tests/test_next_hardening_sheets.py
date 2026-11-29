"""Hostile, damaged and misleading workbooks read by flatread.next's ``Sheet``, and how often a read loads one.

The guarantees of the workbook module (``flatread._excel``) and of a sheet's reading that 7.x's sheet tests held
through its readers, held here through next's: a sheet spanning past what calamine is let build refused before it
loads, a body that is no readable workbook refused, a BIFF cell xlrd cannot read named, a misleading cell refused or
read as next reads it, never as another value, and the opens and loads each kind of read pays. Where next reads a body
otherwise than 7.x did, a test's docstring says how.
"""

import collections
import datetime as dt
import io
import re
import struct
import typing
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import fastexcel
import msgspec
import pytest
from xlrd import compdoc

from flatread import _excel
from flatread import next as fr
from flatread.errors import ReadError, UnknownLayoutError
from flatread.next import extend as fx
from tests.support.xlsx import Cell, workbook

if TYPE_CHECKING:
    from collections.abc import Callable

    import polars as pl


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


def _grid(body: bytes, sheet: str | None = None) -> pl.DataFrame:
    """Return the text of *sheet*'s grid as next's ``Sheet`` reads it (7.x's ``sheet_grid``), the one for ``None``."""
    return fr.Sheet(sheet=sheet).grid(io.BytesIO(body), fx.ReadContext(body=body)).text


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


# --- A panic of calamine's is a ReadError, at its source ---

_PANICS = _raw(f'<row r="1">{_text("A1", "Day")}</row>', f'<row r="2">{_day("A2", -1e13)}</row>')


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(lambda: fr.Reader(_DayText, fr.Sheet(sheet="S")).rows(_PANICS), id="the one load"),
        pytest.param(lambda: fr.Reader(_Day, fr.Sheet(sheet="S"), null_values=["."]).rows(_PANICS), id="the grid"),
        pytest.param(lambda: fr.Reader(_Note, fr.Sheet(sheet="S"), table=fr.Cut()).rows(_PANICS), id="Cut"),
        pytest.param(lambda: _grid(_PANICS), id="the grid alone"),
        pytest.param(lambda: fr.Reader(_Note, fr.Sheet(sheet=0), table=fr.Found(key="note")).rows(_PANICS), id="Found"),
    ],
)
def test_a_cell_calamine_panics_on_is_a_read_error(read: Callable[[], object]) -> None:
    """A date cell of serial -1e13 makes calamine panic (``TimeDelta::milliseconds out of bounds``) in every load."""
    with pytest.raises(ReadError, match="TimeDelta"):
        read()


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
    """A boolean field's text cell is typed by the text readers' rules, where 7.x refused it as no boolean cell."""
    body = workbook({"S": [["A", "F"], ["x", True], ["y", word]]})
    rows = fr.Reader(row, fr.Sheet(sheet="S")).rows(body)
    assert [msgspec.structs.astuple(read) for read in rows] == [("x", True), ("y", word == "true")]


# --- A text cell in a number field ---


@pytest.mark.parametrize("text", ["1e3", "1.0", "+5", "05", "inf", "nan", "1E400", "Infinity"])
@pytest.mark.parametrize("number", [1, None], ids=["beside a number", "alone"])
def test_a_text_cell_its_float_load_reads_as_a_number_is_no_number_cell_in_an_int_field(
    text: str, number: int | None
) -> None:
    """Refused as a text cell, where 7.x named it no whole number."""
    body = _sheet(*([number] if number is not None else []), text)
    row = 3 if number is not None else 2
    with pytest.raises(ReadError, match=f"^the 'Count' cell '{re.escape(text)}' is not a number cell: row {row}$"):
        fr.Reader(_Count, fr.Sheet(sheet="S")).rows(body)


@pytest.mark.parametrize("text", ["1e3", "2.50", ".5", "+2.5", "nan", "-inf"])
def test_a_text_cell_its_float_load_reads_as_a_number_is_no_number_cell_in_a_float_field(text: str) -> None:
    """Refused as a text cell, where 7.x named it no number."""
    with pytest.raises(ReadError, match=f"^the 'Share' cell '{re.escape(text)}' is not a number cell: row 3$"):
        fr.Reader(_Share, fr.Sheet(sheet="S")).rows(_sheet(1.5, text, label="Share"))


def test_number_cells_of_every_shape_fastexcel_writes_still_read() -> None:
    """A number cell's text: no exponent past 1e15, a negative zero, nine decimals rounded, a tiny number's ``0``."""
    numbers = [1e20, -0.0, 1 / 3, 1.5e-10, -2.5, 0.1 + 0.2]
    body = _sheet(*numbers, ".", label="Share")
    assert [row.share for row in fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=["."]).rows(body)] == [
        *numbers,
        None,
    ]


_TEXT_NUMBERS = fr.Sheet(sheet="S", text_numbers=True)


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
        fr.Reader(_Count, _TEXT_NUMBERS).rows(_sheet(1, text))


def test_a_number_text_sheet_reads_whole_numbers_and_decimals_written_as_text() -> None:
    assert fr.Reader(_Count, _TEXT_NUMBERS).rows(_sheet(1, "-12", "007", "9007199254740993")) == [
        _Count("a", 1),
        _Count("a", -12),
        _Count("a", 7),
        _Count("a", 9007199254740993),
    ]
    shares = fr.Reader(_Share, _TEXT_NUMBERS).rows(_sheet(0.6, "1.03", ".5", "-2", label="Share"))
    assert [row.share for row in shares] == [0.6, 1.03, 0.5, -2.0]


@pytest.mark.parametrize("text", ["1e3", "nan", "inf", "1,5"])
def test_a_number_text_sheet_reads_a_float_fields_text_as_a_decimal_only(text: str) -> None:
    with pytest.raises(ReadError, match=f"the 'Share' cell '{re.escape(text)}' is not a number: row 3"):
        fr.Reader(_Share, _TEXT_NUMBERS).rows(_sheet(1.5, text, label="Share"))


def test_a_number_text_sheet_refuses_a_number_cell_that_is_no_whole_number() -> None:
    """A number cell of ``3.0000000004``, named by every digit it holds, where 7.x named it by its text ``3``."""
    with pytest.raises(ReadError, match=r"^the 'Count' cell '3\.0000000004' is not a whole number: row 2$"):
        fr.Reader(_Count, _TEXT_NUMBERS).rows(_sheet(3.0000000004))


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
    """A date cell's text, which a text field holds only marked ``AsWritten()`` (7.x's ``BiffSheet`` did not ask)."""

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
    # fastexcel reads serial 60, the 1900-02-29 Excel's 1900 system counts, as serial 59's day: the cell is refused,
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
        (2.0, "2"),
        (1e20, "100000000000000000000"),
        ("0.10", "0.10"),
        ("1e3", "1e3"),
        ("0.1234567891234", "0.1234567891234"),
        (True, "true"),
    ],
)
def test_an_as_written_fields_cell_reads_with_every_digit(cell: Cell, text: str) -> None:
    """A number or boolean cell is a text field's only marked ``AsWritten()``, which keeps a word for none too.

    7.x read either into a plain text field, and its word for none (``.``) as none.
    """
    body = workbook({"S": [["Name", "Code"], ["a", cell], ["b", "."]]})
    assert fr.Reader(_Code, fr.Sheet(sheet="S"), null_values=["."]).rows(body) == [_Code("a", text), _Code("b", ".")]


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
    """In an int field too, ``2.5`` among them, which 7.x named no whole number first."""
    message = f"the 'Share' cell '{re.escape(text)}' is not a number cell: row {row}"
    with pytest.raises(ReadError, match=message):
        fr.Reader(_Share, fr.Sheet(sheet="S"), null_values=null_values).rows(_sheet(*cells, text, label="Share"))
    with pytest.raises(ReadError, match=message.replace("Share", "Count")):
        fr.Reader(_Count, fr.Sheet(sheet="S"), null_values=null_values).rows(_sheet(*cells, text))


def test_a_number_text_sheet_reads_a_text_cell_written_as_a_number() -> None:
    assert [row.count for row in fr.Reader(_Count, _TEXT_NUMBERS).rows(_sheet(1, "2", "-3"))] == [1, 2, -3]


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
    """Refused as text each field's own rules do not read, where 7.x named it no number, boolean cell or date cell."""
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


def _loads(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    load = fastexcel.ExcelReader.load_sheet
    monkeypatch.setattr(fastexcel.ExcelReader, "load_sheet", lambda *a, **k: calls.append(a) or load(*a, **k))
    return calls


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
            _data(_A1, '<row r="2"><c r="AA2"/></row>', '<row r="400000"><c r="A400000"><v>1</v></c></row>'),
            "400000 rows by 27",
            id="past Z and far down",
        ),
        pytest.param(_data(_A1, '<row r="2"><c s=">" r="J1000000"><v>1</v></c></row>'), "1000000", id="> in a value"),
        pytest.param(_data(_A1, f'<row r="900000">{_TEN}</row>'), "900000 rows by 10", id="cells without r"),
        pytest.param(_data(_A1, '<row r="899999"/>', f"<row>{_TEN}</row>"), "900000 rows by 10", id="row after r"),
        pytest.param(_data(f"<row>{'<c><v>1</v></c>' * 16_385}</row>"), "1 rows by 16385 columns", id="a long row"),
        pytest.param(
            '<x:worksheet xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><x:sheetData>'
            '<x:row r="1"><x:c r="A1"><x:v>1</x:v></x:c><x:c r="J1000000"><x:v>1</x:v></x:c></x:row>'
            "</x:sheetData></x:worksheet>",
            "1000000 rows by 10",
            id="prefixed",
        ),
    ],
)
def test_a_sheet_spanning_past_the_cap_is_refused_before_a_load(
    sheet: str, span: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _loads(monkeypatch)
    with pytest.raises(ReadError, match=f"a sheet of the workbook spans {span}"):
        fr.Reader(_Note, fr.Sheet(sheet="S")).rows(_parts(sheet))
    assert calls == []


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
def test_only_a_sheet_loaded_is_bounded(far: str, monkeypatch: pytest.MonkeyPatch) -> None:
    body = _beside_a_far_sheet(far)
    assert _grid(body, "S")["0"][0] == "x"
    spans: list[str] = []
    span = _excel._xlsx_span
    monkeypatch.setattr(
        _excel, "_xlsx_span", lambda archive, name, text: spans.append(name) or span(archive, name, text)
    )
    with pytest.raises(ReadError, match="spans 1000000 rows by 10 columns"):
        _grid(body, far)
    assert spans == ["xl/worksheets/sheet2.xml"]


def test_a_sheet_loaded_by_its_index_bounds_every_sheet(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _loads(monkeypatch)
    with pytest.raises(ReadError, match="spans 1000000 rows by 10 columns"):
        _excel._workbook(_beside_a_far_sheet("Far")).load_sheet(0)
    assert calls == []


def test_a_sheet_loaded_again_is_bounded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    spans: list[str] = []
    span = _excel._xlsx_span
    monkeypatch.setattr(
        _excel, "_xlsx_span", lambda archive, name, text: spans.append(name) or span(archive, name, text)
    )
    reader = _excel._workbook(_beside_a_far_sheet("Far"))
    for _ in range(2):
        reader.load_sheet("S", header_row=None)
    assert spans == ["xl/worksheets/sheet1.xml"]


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
def test_a_number_fields_text_cell_is_told_however_the_part_writes_it(
    cell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Told by the grid's loads, where 7.x scanned the sheet's part for the cell's ``t``: three loads either way."""
    calls = _loads(monkeypatch)
    with pytest.raises(ReadError, match=r"the 'V' cell '2' is not a number cell: row 2"):
        fr.Reader(_Measure, fr.Sheet(sheet="S"), null_values=["."]).rows(_parts(_data(_V1, f'<row r="2">{cell}</row>')))
    assert len(calls) == 3  # the grid's text, float and boolean loads; the boolean load reads no text cell, so tells it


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
def test_the_one_load_names_a_word_for_none_in_a_number_field(row: type[msgspec.Struct], word: str) -> None:
    """The strict load reads these words as none, as an empty cell, so the grid reads the sheet and names the text cell.

    7.x named it no number. The reader declares no null_values.
    """
    body = workbook({"S": [["K", "Total"], ["a", 1.5], ["b", word]]})
    with pytest.raises(ReadError, match=f"^the 'Total' cell '{re.escape(word)}' is not a number cell: row 3$"):
        fr.Reader(row, fr.Sheet(sheet="S")).rows(body)


@pytest.mark.parametrize(
    ("sheet", "span"),
    [
        (_data(_A1, '<row r="2"><c r="J1000000"><v>1</v></c></row>'), "1000000 rows by 10"),
        (_data(_A1, f'<row r="900000">{_TEN}</row>'), "900000 rows by 10"),
        (_data(_A1, f'<row r="2"><c r="B2" t="inlineStr"><is><t>{"y" * 100}</t></is></c></row>'), None),
    ],
)
def test_a_sheet_part_is_scanned_in_chunks_no_tag_spans(
    sheet: str, span: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_excel, "_CHUNK", 16)
    if span is None:
        assert _grid(_parts(sheet))["0"][0] == "x"
        return
    with pytest.raises(ReadError, match=f"spans {span}"):
        _grid(_parts(sheet))


def test_an_error_not_fastexcels_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object, **__: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(fastexcel, "read_excel", broken)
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
    """Refused for the sheets the workbook holds, none, where 7.x's ``FoundSheet`` said it has no sheet."""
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


# --- How often a read opens the workbook and loads its sheet ---


class _Item(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    count: Annotated[int, fr.Label("Count")]


class _WrittenItem(msgspec.Struct, frozen=True, gc=False):
    """An item whose name may be a number cell, which next reads into a text field only as written."""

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
        "a column of mixed kinds",
        fr.Reader(_WrittenItem, fr.Sheet(sheet="S")),
        workbook({"S": [*_TABLE, [2, 3]]}),
        3,
        3,
    ),
    ("words for none", fr.Reader(_Item, fr.Sheet(sheet="S"), null_values=["."]), workbook({"S": _TABLE}), 3, 3),
    (
        "Beside",
        fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Beside()),
        workbook({"S": [["Name", "Count", "x"], ["a", 1, "y"]]}),
        3,
        3,
    ),
    ("Noted", fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Noted()), workbook({"S": [*_TABLE, ["Source: x"]]}), 3, 3),
    (
        "Noted, ending undated",
        fr.Reader(_Dated, fr.Sheet(sheet="S"), table=fr.Noted(ends="undated")),
        workbook({"S": [["Day", "Value"], [_LOADS_DAY, 1.5], ["note"]]}),
        3,
        4,
    ),
    (
        "Padded",
        fr.Reader(_Item, fr.Sheet(sheet="S"), cells=[fr.Padded()]),
        workbook({"S": [["Name", "Count"], [" a", 1]]}),
        3,
        3,
    ),
    (
        "text numbers",
        fr.Reader(_Item, fr.Sheet(sheet="S", text_numbers=True)),
        workbook({"S": [["Name", "Count"], ["a", "1"]]}),
        4,
        4,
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
        3,
        3,
    ),
    (
        "Preamble",
        fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Preamble()),
        workbook({"S": [["banner"], ["link"], *_TABLE]}),
        3,
        3,
    ),
    ("the one sheet", fr.Reader(_Item, fr.Sheet()), workbook({"Any name": _TABLE}), 1, 1),
    (
        "groups over a header, read long",
        fr.Reader(_Answer, fr.Sheet(sheet="S"), table=fr.Cut(header_row=2, above=1), shape=_GROUPS),
        workbook({"S": [["a link", "One", None, "Two"], [None, "a", "b", "a"], [_LOADS_DAY, 1, None, 3]]}),
        3,
        4,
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
        3,
        4,
    ),
    (
        "a date Cell over a column of numbers",
        fr.Reader(_Over, fr.Sheet(sheet="S"), table=fr.Header(header_row=2)),
        workbook({"S": [[None, _LOADS_DAY], *_TABLE]}),
        3,
        4,
    ),
    (
        "a date and a time Cell over one column of numbers",
        fr.Reader(_Twice, fr.Sheet(sheet="S"), table=fr.Header(header_row=3)),
        workbook({"S": [[None, _LOADS_DAY], [None, dt.time(9, 30)], *_TABLE]}),
        3,
        4,
    ),
    ("Cut", fr.Reader(_Item, fr.Sheet(sheet="S"), table=fr.Cut()), workbook({"S": _TABLE}), 3, 3),
    (
        "cells without references",
        fr.Reader(_Item, fr.Sheet(sheet="S"), cells=[fr.Padded()]),
        _unreferenced(workbook({"S": _TABLE})),
        3,
        3,
    ),
]


def _counted[**P, R](calls: list[str], name: str, call: Callable[P, R]) -> Callable[P, R]:
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        calls.append(name)  # a list, not a Counter: the grid's loads run in threads of their own
        return call(*args, **kwargs)

    return wrapper


@pytest.mark.parametrize(
    ("reader", "body", "opens", "loads"), [read[1:] for read in _READS], ids=[read[0] for read in _READS]
)
def test_how_often_a_read_opens_the_workbook_and_loads_a_sheet(
    reader: fr.Reader[typing.Any], body: bytes, opens: int, loads: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A header and its rows of plain fields are read typed, one open and one load; any other read is its grid's.

    The grid loads the sheet's text, floats and booleans, the last two each from a workbook it opens for itself, so
    three opens and three loads, and a column holding a moment is loaded once more; a typed read that is unsure first
    costs one of each (text numbers). A workbook read sheet by sheet opens once, each sheet typed in one load. Each
    count is next's own: 7.x's readers paid one open and one to six loads.
    """
    calls: list[str] = []
    monkeypatch.setattr(fastexcel, "read_excel", _counted(calls, "read_excel", fastexcel.read_excel))
    monkeypatch.setattr(
        fastexcel.ExcelReader, "load_sheet", _counted(calls, "load_sheet", fastexcel.ExcelReader.load_sheet)
    )
    assert reader.rows(body)
    assert collections.Counter(calls) == {"read_excel": opens, "load_sheet": loads}


# --- A workbook read sheet by sheet ---


def test_a_sheet_read_sheet_by_sheet_keeps_its_errors_kind() -> None:
    """Its error names the sheet as its member, where 7.x opened its message with ``the 'Report 2026' sheet: ``."""
    reader = fr.Reader(_Year, fr.Sheet(sheet=re.compile(r"Report (?P<year>\d{4})"), every=True))
    with pytest.raises(UnknownLayoutError, match=r"^the header \['Other'\] is not \['Name'\]$") as caught:
        reader.rows(workbook({"Report 2025": [["Name"], ["a"]], "Report 2026": [["Other"], ["b"]]}))
    assert caught.value.member == "Report 2026"


# --- BIFF bodies 7.x held in the tests of its other readers ---


def test_a_biff_sheet_names_the_sheet_row() -> None:
    """An error names the sheet's own row, an empty row above it counted, as 7.x's ``BiffSheet`` named it.

    next refuses the empty row inside the table unless the sheet drops it, and names the cell no number cell, where
    7.x's ``BiffSheet`` passed over the row and named the cell no whole number.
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
    """A BIFF3 workbook cut inside its last record, which xlrd cannot read: refused, as 7.x's ``BiffSheet`` did."""
    with pytest.raises(ReadError, match=r"^the body is not a readable BIFF3 or BIFF4 workbook: "):
        fr.Reader(_When, fr.Sheet()).rows(_biff3(_biff_date(59.0))[:-7])
