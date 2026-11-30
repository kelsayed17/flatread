"""The reader: a row struct and a pipeline of stage values, each stage one job, and the engine that types a read."""

import contextlib
import dataclasses
import datetime as dt
import io
import math
import pickle
import re
import struct
import typing
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from unittest import mock

import msgspec
import polars as pl
import pytest
from polars.series.string import StringNameSpace

import flatread as fr
from flatread import extend as fx
from flatread._reports import _alternation
from flatread.errors import (
    ControlTotalError,
    CorruptArchiveError,
    EmptyBodyError,
    EncodingError,
    LayoutError,
    RaggedRowError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)
from flatread.extend import Column, PdfLine
from flatread.fields import AsWritten, Carried, Flag, Format, Joined, Label, Link, NonFinite, NumberText, Span
from flatread.fields import Cell as At
from tests.support import html, sdmx
from tests.support.pdf import pdf
from tests.support.xlsx import Cell, workbook
from tests.support.zips import HOSTILE
from tests.test_native import _reference as _by_csv

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from scrapling.parser import Selector as Element


class _Price(msgspec.Struct, frozen=True):
    symbol: str
    close: float
    day: dt.date


_PRICES = fr.Reader(_Price, fr.Csv())


def test_a_csv_s_header_names_each_field_by_its_own_name_and_a_bare_date_is_iso_8601() -> None:
    assert _PRICES.rows(b"symbol,close,day\nACME,1.5,2026-11-16\n") == [_Price("ACME", 1.5, dt.date(2026, 11, 16))]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", EmptyBodyError),
        (b"symbol,close,day\nACME,1.5\n", RaggedRowError),
        (b"symbol,close,day\nACME,1.5,2026-11-16\n\nBETA,2,2026-11-16\n", ReadError),
        (b"symbol,close,day\nACME,x,2026-11-16\n", ReadError),
        (b"symbol,close,day\nACME,1.5,11/16/2026\n", ReadError),
        (b'symbol,close,day\n"ACME,1.5,2026-11-16\n', TruncatedFileError),
        (b"\nsymbol,close,day\n", UnknownLayoutError),
    ],
)
def test_a_csv_that_is_not_its_table_raises(body: bytes, error: type[ReadError]) -> None:
    with pytest.raises(error) as caught:
        _PRICES.frame(body)
    assert type(caught.value) is error


@pytest.mark.parametrize("separator", ["", "||", "\n"])
def test_a_csv_separator_that_is_not_one_character_is_refused_when_built(separator: str) -> None:
    with pytest.raises(LayoutError, match="separator"):
        fr.Csv(separator=separator)


def test_a_misspelled_stage_setting_is_a_type_error_at_the_call() -> None:
    with pytest.raises(TypeError):
        fr.Csv(sep="|")  # ty: ignore[unknown-argument]


class _Stamped(msgspec.Struct, frozen=True):
    symbol: str
    stamp: Annotated[dt.date, Format("%Y%m%d")]


def test_a_trailer_states_a_field_on_every_row_and_counts_them() -> None:
    reader = fr.Reader(
        _Stamped, fr.Csv(separator="|"), table=fr.Trailer(re.compile(r"(?P<stamp>\d{8})\|(?P<count>\d+)"))
    )
    assert reader.rows(b"symbol\nACME\nBETA\n20261116|2\n") == [
        _Stamped("ACME", dt.date(2026, 11, 16)),
        _Stamped("BETA", dt.date(2026, 11, 16)),
    ]
    assert reader.rows(b"symbol\n20261116|0\n") == []  # the trailer vouches for a table of no rows
    with pytest.raises(ControlTotalError):
        reader.frame(b"symbol\nACME\n20261116|2\n")
    with pytest.raises(TruncatedFileError):
        reader.frame(b"symbol\nACME\nBETA\n")


@dataclasses.dataclass(frozen=True)
class _Stamping:
    """A finder of one's own stating the stamp of every row, and where it stated it (``read.stated_at``), if *at*."""

    at: int | str | None = None
    stated: typing.ClassVar[frozenset[str]] = frozenset({"stamp"})
    vouches: typing.ClassVar[bool] = False

    def find(self, grid: fx.Grid, read: fx.ReadContext) -> fx.Table:
        read.stated["stamp"] = "20261340"
        if self.at is not None:
            read.stated_at["stamp"] = self.at
        return fr.Header().find(grid, read)


def test_a_stated_value_its_field_refuses_names_the_row_stating_it() -> None:
    trailer = fr.Trailer(re.compile(r"(?P<stamp>\d{8})\|(?P<count>\d+)"))
    titled = fr.Titled([re.compile("Prices"), re.compile(r"as of (?P<stamp>\d+)")])
    for reader, body, row in (
        (fr.Reader(_Stamped, fr.Csv(separator="|"), table=trailer), b"symbol\nACME\nBETA\n20261340|2\n", 4),
        (fr.Reader(_Stamped, fr.Csv(), table=titled), b"Prices\nas of 20261340\nsymbol\nACME\n", 2),
        (
            fr.Reader(_Stamped, fr.Sheet(), table=titled),
            workbook({"S": [["Prices"], ["as of 20261340"], ["symbol"], ["ACME"]]}),
            2,
        ),
        (fr.Reader(_Stamped, fr.Csv(), table=_Stamping(at=1)), b"symbol\nACME\n", 1),  # a row it records
    ):
        with pytest.raises(ReadError) as caught:
            reader.rows(body)
        assert (str(caught.value), caught.value.row, caught.value.label) == (
            f"the 'stamp' cell '20261340' is not a date written %Y%m%d: row {row}",
            row,
            "stamp",
        )


def test_a_stated_value_no_row_states_is_named_by_what_states_it() -> None:
    named = re.compile(r"prices(?P<stamp>\d+)")
    for reader, body, where in (
        (
            fr.Reader(_Stamped, fr.Csv(), source=fr.Zip(named, every=True)),
            _zipped({"prices20261340": b"symbol\nACME\n"}),
            "the part's name",
        ),
        (
            fr.Reader(_Stamped, fr.Sheet(sheet=named, every=True)),
            workbook({"prices20261340": [["symbol"], ["ACME"]]}),
            "the part's name",
        ),
        (fr.Reader(_Stamped, fr.Csv(), table=_Stamping(at="the file's name")), b"symbol\nACME\n", "the file's name"),
        (fr.Reader(_Stamped, fr.Csv(), table=_Stamping()), b"symbol\nACME\n", "the stated values"),  # none recorded
    ):
        with pytest.raises(ReadError) as caught:
            reader.rows(body)
        assert (str(caught.value), caught.value.row, caught.value.label) == (
            f"the 'stamp' value '20261340' of {where} is not a date written %Y%m%d",
            None,
            "stamp",
        )


class _Required(msgspec.Struct, frozen=True, gc=False):
    symbol: str
    code: int


class _OneOrTwo(msgspec.Struct, frozen=True, gc=False):
    symbol: str
    code: Literal[1, 2]


class _AtLeastFive(msgspec.Struct, frozen=True, gc=False):
    symbol: str
    code: Annotated[int, msgspec.Meta(ge=5)]


class _Rate(msgspec.Struct, frozen=True, gc=False):
    symbol: str
    code: float


#: Each rule a stated value is held to beside its type: a struct of it, a value breaking it, and the error of one a
#: trailer's line states (row 3) and of one a part's name states.
_STATED_RULES = [
    (
        _Required,
        None,
        "the ['code'] columns have an empty cell, a short row or no column, and every cell holds a value: row 3",
        "the 'code' value of the part's name is empty, and every row holds one",
    ),
    (
        _OneOrTwo,
        "3",
        "the 'code' cell 3 is not one of its values [1, 2]: row 3",
        "the 'code' value 3 of the part's name is not one of its values [1, 2]",
    ),
    (
        _AtLeastFive,
        "3",
        "the 'code' cell 3 is not at least 5: row 3",
        "the 'code' value 3 of the part's name is not at least 5",
    ),
    (
        _Rate,
        "nan",
        "the ['code'] column holds NaN or an infinity, which is no number here: row 3",
        "the 'code' value nan of the part's name is NaN or an infinity, which is no number here",
    ),
]


@pytest.mark.parametrize(
    ("row", "text", "by_trailer", "by_name"), _STATED_RULES, ids=["required", "Literal", "Meta", "NaN"]
)
def test_a_stated_value_breaking_a_rule_names_where_it_was_stated(
    row: type[msgspec.Struct], text: str | None, by_trailer: str, by_name: str
) -> None:
    trailer = fr.Reader(row, fr.Csv(), table=fr.Trailer(re.compile(r"END(?: (?P<code>\S+))?")))
    parts = fr.Reader(row, fr.Csv(), source=fr.Zip(re.compile(r"x(?P<code>\w+)?\.csv"), every=True))
    end = b"END" if text is None else f"END {text}".encode()
    for reader, body, message, at in (
        (trailer, b"symbol\nACME\n" + end + b"\n", by_trailer, 3),
        (parts, _zipped({f"x{text or ''}.csv": b"symbol\nACME\n"}), by_name, None),
    ):
        with pytest.raises(ReadError) as caught:
            reader.rows(body)
        assert (str(caught.value), caught.value.row, caught.value.label) == (message, at, "code")


@pytest.mark.parametrize(
    ("row", "values", "words"),
    [
        (
            _Stamped,
            {"stamp": "20261340"},
            "the 'stamp' value '20261340' of the given values is not a date written %Y%m%d",
        ),
        (_Required, {"code": "NA"}, "the 'code' value of the given values is empty, and every row holds one"),
        (_OneOrTwo, {"code": "3"}, "the 'code' value 3 of the given values is not one of its values [1, 2]"),
        (_AtLeastFive, {"code": "3"}, "the 'code' value 3 of the given values is not at least 5"),
        (
            _Rate,
            {"code": "nan"},
            "the 'code' value nan of the given values is NaN or an infinity, which is no number here",
        ),
    ],
    ids=["type", "a word for none", "Literal", "Meta", "NaN"],
)
def test_a_given_value_its_field_refuses_is_refused_when_the_reader_is_built(
    row: type[msgspec.Struct], values: dict[str, str], words: str
) -> None:
    # Every read would refuse it, so the reader is declared wrong, wherever its finders hand the Given on.
    for format, table in (  # noqa: A001 (the stage's name)
        (fr.Csv(), fr.Given(values)),
        (fr.Csv(), fr.Trailer(re.compile("END"), table=fr.Given(values))),
        (fr.Csv(), fr.Sectioned(re.compile("symbol"), table=fr.Given(values))),
        (fr.Sheet(), fr.Beside(table=fr.Given(values))),
    ):
        with pytest.raises(LayoutError) as caught:
            fr.Reader(row, format, table=table, null_values=["NA"])
        assert str(caught.value) == words


@pytest.mark.parametrize(
    "table",
    [
        fr.Trailer(re.compile(r"(?P<stamp>\d{8})")),
        fr.Titled([re.compile(r"as of (?P<stamp>\d{8})")]),
        fr.Sectioned(re.compile("symbol"), table=fr.Trailer(re.compile(r"(?P<stamp>\d{8})"))),
    ],
    ids=["a Trailer", "a Titled", "a Sectioned over a Trailer"],
)
def test_a_field_given_and_stated_by_the_given_s_own_finder_is_refused_when_built(table: fx.TableFinder) -> None:
    # The finder's value would be read, which it notes after the Given's.
    with pytest.raises(
        LayoutError,
        match=r"^the fields \['stamp'\] are given and stated by its table finder both, whose value would be",
    ):
        fr.Reader(_Stamped, fr.Csv(), table=fr.Given({"stamp": "20261116"}, table=table))


def test_a_body_that_is_its_trailer_alone_lacks_its_header() -> None:
    reader = fr.Reader(
        _Stamped, fr.Csv(separator="|"), table=fr.Trailer(re.compile(r"(?P<stamp>\d{8})\|(?P<count>\d+)"))
    )
    with pytest.raises(ReadError) as caught:
        reader.rows(b"20261116|0\n")
    assert (type(caught.value), str(caught.value), caught.value.row) == (
        UnknownLayoutError,
        "the body is its trailer '20261116|0' alone: no header stands above it",
        1,
    )


class TestATrailerOverATable:
    """``Trailer(pattern, table=...)``: the file's last line its trailer, and a finder of the table above it."""

    class Count(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        count: Annotated[int, Label("Count")]

    _ROWS = re.compile(r"Rows: (?P<count>\d+)")

    @pytest.mark.parametrize(
        ("table", "body"),
        [
            (fr.Header(header_row=2), b"Report\nName,Count\na,1\nRows: 1\n"),
            (fr.Titled([re.compile("Report")]), b"Report\nName,Count\na,1\nRows: 1\n"),
            (fr.Preamble(), b"Report\n\nName,Count\na,1\nRows: 1\n"),
            (fr.Header(header=fr.Named(), strip=True), b" Count , Name \n1,a\nRows: 1\n"),
            (fr.Headerless(), b"a,1\nRows: 1\n"),
            (fr.Noted(), b"Name,Count\na,1\nSource: x\nRows: 1\n"),
            (fr.Cut(), b"Name,Count\n\na,1\nRows: 1\n"),
            (fr.Found(key="name"), b"Report\nName,Count\n--\na,1\nRows: 1\n"),
        ],
        ids=["Header(header_row=2)", "Titled", "Preamble", "Named and stripped", "Headerless", "Noted", "Cut", "Found"],
    )
    def test_its_finder_reads_the_table_above_the_trailer_which_counts_its_rows(
        self, table: fx.TableFinder, body: bytes
    ) -> None:
        reader = fr.Reader(self.Count, fr.Csv(), table=fr.Trailer(self._ROWS, table=table))
        assert reader.rows(body) == [self.Count("a", 1)]
        with pytest.raises(ControlTotalError, match=r"^the trailer counts 2 rows, and the body holds 1$"):
            reader.rows(body.replace(b"Rows: 1", b"Rows: 2"))

    def test_a_titled_table_closed_by_a_trailer_states_the_fields_of_both(self) -> None:
        class Stamped(msgspec.Struct, frozen=True, gc=False):
            symbol: str
            on: Annotated[dt.date, Format("%Y%m%d")]
            stamp: Annotated[dt.date, Format("%Y%m%d")]

        titled = fr.Titled([re.compile(r"Prices as of (?P<on>\d{8})")])
        trailer = fr.Trailer(re.compile(r"(?P<stamp>\d{8}) (?P<count>\d+)"), table=titled)
        reader = fr.Reader(Stamped, fr.Csv(), table=trailer)
        body = b"Prices as of 20261113\nsymbol\nACME\n20261116 1\n"
        assert reader.rows(body) == [Stamped("ACME", dt.date(2026, 11, 13), dt.date(2026, 11, 16))]
        assert sorted(fx.frame_and_context(reader, body)[1].matches) == ["title 0", "trailer"]
        # The trailer's count is its own to check, never a title's.
        with pytest.raises(ControlTotalError, match=r"^the trailer counts 2 rows, and the body holds 1$"):
            reader.rows(b"Prices as of 20261113\nsymbol\nACME\n20261116 2\n")

    def test_a_body_that_is_its_trailer_alone_holds_a_table_only_where_its_finder_reads_no_header(self) -> None:
        for table in (fr.Header(), fr.Titled([re.compile("Report")]), fr.Preamble()):
            reader = fr.Reader(self.Count, fr.Csv(), table=fr.Trailer(self._ROWS, table=table))
            with pytest.raises(UnknownLayoutError, match=r"^the body is its trailer 'Rows: 0' alone: no header stands"):
                reader.rows(b"Rows: 0\n")
        headerless = fr.Reader(self.Count, fr.Csv(), table=fr.Trailer(self._ROWS, table=fr.Headerless()))
        assert headerless.rows(b"Rows: 0\n") == []

    def test_a_blank_line_after_the_trailer_is_as_its_format_s_blank_rows_says(self) -> None:
        body = b"Name,Count\na,1\nRows: 1\n\n\n"
        with pytest.raises(ReadError) as caught:
            fr.Reader(self.Count, fr.Csv(), table=fr.Trailer(self._ROWS)).rows(body)
        assert (type(caught.value), str(caught.value), caught.value.row) == (
            ReadError,
            "row 4 is blank, after the trailer on row 3: its format's blank_rows refuses one",
            4,
        )
        for blank_rows in ("drop", "keep"):
            reader = fr.Reader(self.Count, fr.Csv(blank_rows=blank_rows), table=fr.Trailer(self._ROWS))
            assert reader.rows(body) == [self.Count("a", 1)]
        cut = fr.Reader(self.Count, fr.Csv(blank_rows="drop"), table=fr.Trailer(self._ROWS))
        with pytest.raises(
            TruncatedFileError, match=r"^the last line 'a,1' is not the file's trailer: the body was cut$"
        ):
            cut.rows(b"Name,Count\na,1\n\n")  # named by its last line holding text

    def test_it_shows_the_reader_its_finder_s_header_rule_and_how_it_reads_a_header(self) -> None:
        class Filed(msgspec.Struct, frozen=True, gc=False):
            file_number: Annotated[str, Label("file_number", alternatives=("file_no",))]
            on: str

        named = fr.Named()
        trailer = fr.Trailer(re.compile(r"as of (?P<on>\S+)"), table=fr.Header(header=named))
        assert (trailer.stated, trailer.vouches, trailer.header, trailer.by_name, trailer.spills) == (
            frozenset({"on"}),
            True,
            named,
            False,
            True,
        )
        found = fr.Trailer(re.compile(r"as of (?P<on>\S+)"), table=fr.Found(key="file_number"))
        assert (found.header, found.by_name, found.spills) == (None, True, False)
        assert fr.Reader(Filed, fr.Csv(), table=found).rows(b"file_no\n001\nas of 2026\n") == [Filed("001", "2026")]
        with pytest.raises(LayoutError, match=r"^the fields \['file_number'\] name Label alternatives"):
            fr.Reader(Filed, fr.Csv(), table=fr.Trailer(re.compile(r"as of (?P<on>\S+)")))

    class Dated(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        on: str

    @pytest.mark.parametrize(
        ("table", "words"),
        [
            (
                fr.Trailer(_ROWS, table=fr.Trailer(re.compile("END"))),
                (
                    r"^a file has one trailer, its last line: a Trailer's table is no Trailer, nor a finder over one,"
                    r" and a Report reads framing$"
                ),
            ),
            (fr.Trailer(_ROWS, table=fr.Given({"on": "x"}, table=fr.Trailer(_ROWS))), r"^a file has one trailer"),
            (fr.Trailer(_ROWS, table=fr.Sectioned(re.compile("Name"), table=fr.Trailer(_ROWS))), r"^a file has one"),
            (fr.Trailer(_ROWS, table=fr.Beside(table=fr.Trailer(_ROWS))), r"^a file has one trailer"),
            (
                fr.Trailer(re.compile(r"as of (?P<on>\S+)"), table=fr.Titled([re.compile(r"(?P<on>\S+)")])),
                r"^the fields \['on'\] are stated by the trailer's groups and its table finder both$",
            ),
            (fr.Trailer(_ROWS, table=fr.Found(key="nope")), r"^the key 'nope' is no field read from a column$"),
            (fr.Given({"on": "x"}, table=fr.Trailer(_ROWS, table=fr.Trailer(_ROWS))), r"^a file has one trailer"),
        ],
        ids=[
            "a trailer",
            "a trailer under a Given",
            "a trailer under a Sectioned",
            "a trailer under a Beside",
            "a field stated twice",
            "its finder's own check",
            "under a finder that hands it on",
        ],
    )
    def test_a_finder_it_cannot_sit_over_is_refused_when_the_reader_is_built(
        self, table: fx.TableFinder, words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(self.Dated, fr.Csv(), table=table)


def test_one_titled_finder_serves_a_csv_and_a_sheet() -> None:
    titled = fr.Titled([re.compile(r"Prices as of (?P<stamp>\d{8})"), re.compile("")])
    csv = fr.Reader(_Stamped, fr.Csv(), table=titled)
    sheet = fr.Reader(_Stamped, fr.Sheet(), table=titled)
    expected = [_Stamped("ACME", dt.date(2026, 11, 16))]
    assert csv.rows(b"Prices as of 20261116\n\nsymbol\nACME\n") == expected
    assert sheet.rows(workbook({"S": [["Prices as of 20261116"], [None], ["symbol"], ["ACME"]]})) == expected
    with pytest.raises(UnknownLayoutError, match="title"):
        csv.frame(b"Prices on 20261116\n\nsymbol\nACME\n")


class _Release(msgspec.Struct, frozen=True):
    period: Annotated[dt.date, Label("Date"), Format("%Y:Q%q")]
    first: Annotated[float | None, Label("First")]


def test_a_sheet_reads_its_cells_as_text_with_every_digit_and_refuses_an_empty_row_inside() -> None:
    reader = fr.Reader(_Release, fr.Sheet(sheet="DATA"), null_values=["#N/A"])
    body = workbook({"DATA": [["Date", "First"], ["2026:Q1", 0.1 + 0.2], ["2026:Q2", "#N/A"]]})
    assert reader.rows(body) == [_Release(dt.date(2026, 1, 1), 0.1 + 0.2), _Release(dt.date(2026, 4, 1), None)]
    with pytest.raises(ReadError, match="empty"):
        reader.frame(workbook({"DATA": [["Date", "First"], ["2026:Q1", 1.0], [None, None], ["2026:Q2", 2.0]]}))
    with pytest.raises(RaggedRowError):
        reader.frame(workbook({"DATA": [["Date", "First"], ["2026:Q1", 1.0, "stray"]]}))


class _Reading(msgspec.Struct, frozen=True):
    station: Annotated[str, Label("")]
    month: str
    value: float | None


def test_a_wide_table_read_long_and_its_cells_cleaned_in_order() -> None:
    reader = fr.Reader(
        _Reading,
        fr.Csv(),
        shape=fr.Long(keys=re.compile(r"[A-Z][a-z]{2}"), empty_cells="drop"),
        cells=[fr.Padded()],
    )
    assert reader.rows(b",Jan,Feb\nA, 1.5 ,\nB,2, 3\n") == [
        _Reading("A", "Jan", 1.5),
        _Reading("B", "Jan", 2.0),
        _Reading("B", "Feb", 3.0),
    ]
    with pytest.raises(UnknownLayoutError, match="key"):
        reader.frame(b",Jan,Total\nA,1,1\n")


class _Bounded(msgspec.Struct, frozen=True):
    symbol: Annotated[str, msgspec.Meta(pattern=r"^[A-Z]+$", max_length=5)]
    close: Annotated[float, msgspec.Meta(ge=0)]


@pytest.mark.parametrize(
    ("row", "words"),
    [("ACME,-1", "at least 0"), ("acme,1", r"is not a match for '\^\[A-Z\]\+\$'"), ("ACMEXY,1", "long")],
)
def test_a_msgspec_meta_is_honored_naming_the_row_by_its_line(row: str, words: str) -> None:
    reader = fr.Reader(_Bounded, fr.Csv())
    assert reader.rows(b"symbol,close\nACME,0\n") == [_Bounded("ACME", 0.0)]
    with pytest.raises(ReadError, match=f"{words}.*: row 3"):
        reader.frame(f"symbol,close\nACME,1\n{row}\n".encode())


def test_a_msgspec_pattern_is_searched_as_msgspec_searches_it() -> None:
    class Coded(msgspec.Struct, frozen=True):
        symbol: Annotated[str, msgspec.Meta(pattern=r"^(?!TEST)[A-Z]+$")]  # a look-ahead
        braced: Annotated[str, msgspec.Meta(pattern=r"^x{1, 2}$")]  # Python's literal text, and a repeat to polars'
        ended: Annotated[str, msgspec.Meta(pattern=r"a+\Z")]  # Python's end, which polars writes \z

    reader = fr.Reader(Coded, fr.Csv(separator="|"))
    assert reader.rows(b"symbol|braced|ended\nACME|x{1, 2}|baa\n") == [Coded("ACME", "x{1, 2}", "baa")]
    assert msgspec.convert({"symbol": "ACME", "braced": "x{1, 2}", "ended": "baa"}, type=Coded)
    for row, label in [("TESTX|x{1, 2}|a", "symbol"), ("ACME|xx|a", "braced"), ("ACME|x{1, 2}|ab", "ended")]:
        with pytest.raises(msgspec.ValidationError):  # msgspec refuses each, as the reader does
            msgspec.convert(dict(zip(["symbol", "braced", "ended"], row.split("|"), strict=True)), type=Coded)
        with pytest.raises(ReadError, match=r"is not a match for .*: row 2$") as caught:
            reader.rows(f"symbol|braced|ended\n{row}\n".encode())
        assert caught.value.label == label


class _Coded(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    code: Annotated[str, Label("Code")]


def test_a_sheet_header_below_row_1_drops_the_rows_above_it_unread() -> None:
    # The sheet's one-load read takes its first row for the header: a sheet whose first row writes the header too, its
    # rows below read as data, is the grid's to read from row 3 (it read x, y and the header's second copy as rows).
    body = workbook({"S": [["Name", "Code"], ["x", "y"], ["Name", "Code"], ["a", "b"]]})
    assert fr.Reader(_Coded, fr.Sheet(), table=fr.Header(header_row=3)).rows(body) == [_Coded("a", "b")]


def test_a_sheet_header_under_empty_rows_is_refused_by_the_one_load_read_as_by_the_grid() -> None:
    body = workbook({"S": [[], [], ["Name", "Code"], ["a", "b"]]})
    for reader in (fr.Reader(_Coded, fr.Sheet()), fr.Reader(_Coded, fr.Sheet(), cells=fr.Padded())):
        with pytest.raises(RaggedRowError, match=r"^row 3 holds a cell right of the header's last, column 0$"):
            reader.rows(body)


def test_a_msgspec_pattern_is_honored_by_a_sheet_s_one_load_read_too() -> None:
    reader = fr.Reader(_Bounded, fr.Sheet())
    assert reader.rows(workbook({"S": [["symbol", "close"], ["ACME", 1.5]]})) == [_Bounded("ACME", 1.5)]
    with pytest.raises(ReadError, match=r"the 'symbol' cell 'acme' is not a match for '\^\[A-Z\]\+\$': row 2"):
        reader.rows(workbook({"S": [["symbol", "close"], ["acme", 1.5]]}))


class _Trade(msgspec.Struct, frozen=True):
    asset: Annotated[str, Label("Asset")]
    shares: Annotated[int, Label("Shares")]
    note: str | None = None


class _Trades:
    """A custom stage: the records of a PDF's table, by its columns' places under its header line."""

    def records(
        self, lines: Sequence[PdfLine], layout: fr.Layout | None, read: fx.ReadContext
    ) -> list[Mapping[str, str]]:
        del read
        assert layout is not None
        edges = layout.edges(lines[0], ["Asset", "Shares"])
        assert edges is not None
        rows = []
        for run in layout.runs(lines[1:]):
            asset, shares = layout.cells(run, edges)
            rows.append({"asset": asset, "shares": shares})
        return rows


def test_a_pdf_s_records_come_from_a_custom_stage_with_the_library_s_layout() -> None:
    reader = fr.Reader(_Trade, fr.Pdf(_Trades(), layout=fr.Layout(row_gap=14.0)), empty=True)
    header = [(72, 720, "Asset"), (300, 720, "Shares")]
    body = pdf([*header, (72, 690, "ACME Corp"), (300, 690, "100"), (72, 660, "BETA"), (300, 660, "7")])
    assert reader.rows(body) == [_Trade("ACME Corp", 100), _Trade("BETA", 7)]
    with pytest.raises(LayoutError, match="names fields"):
        fr.Reader(_Trade, fr.Pdf(_Wrong(), layout=fr.Layout(row_gap=14.0))).frame(body)


class _Wrong:
    def records(
        self, lines: Sequence[PdfLine], layout: fr.Layout | None, read: fx.ReadContext
    ) -> list[Mapping[str, str]]:
        del lines, layout, read
        return [{"asset": "A", "shares": "1", "price": "2"}]


def test_a_reader_holds_no_read_s_state() -> None:
    reader = fr.Reader(_Stamped, fr.Csv(separator="|"), table=fr.Trailer(re.compile(r"(?P<stamp>\d{8})")))
    _, first = fx.frame_and_context(reader, b"symbol\nACME\n20261116\n")
    _, second = fx.frame_and_context(reader, b"symbol\nBETA\n20261117\n")
    assert first.stated == {"stamp": "20261116"}
    assert second.stated == {"stamp": "20261117"}


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"symbol,close,day\nACME,1.5,2026-11-16", TruncatedFileError),
        (b"symbol,close,day\n\xffACME,1.5,2026-11-16\n", EncodingError),
        (b'symbol,close,day\n"AC"ME,1.5,2026-11-16\n', ReadError),
        (b"symbol,cl\x00ose,day\n", UnknownLayoutError),
    ],
)
def test_a_csv_that_ends_otherwise_is_not_utf_8_or_misquotes_raises(body: bytes, error: type[ReadError]) -> None:
    with pytest.raises(error):
        fr.Reader(_Price, fr.Csv(final_line_ending=True), empty=True).frame(body)


def test_a_csv_quote_that_is_its_separator_is_refused_when_built() -> None:
    with pytest.raises(LayoutError, match="its quote too"):
        fr.Csv(separator="'", quote="'")


def test_a_repeated_heading_is_a_column_of_its_own_and_so_not_the_row_s() -> None:
    class Pair(msgspec.Struct, frozen=True):
        rate: Annotated[str, Label("Rate")]

    with pytest.raises(UnknownLayoutError, match="is not"):
        fr.Reader(Pair, fr.Csv()).frame(b"Rate,Rate\n1,2\n")


def test_titled_names_titles_and_counts_rows() -> None:
    with pytest.raises(LayoutError, match="no titles"):
        fr.Titled([])
    reader = fr.Reader(_Price, fr.Csv(), table=fr.Titled([re.compile(r"(?P<count>\d+) rows")]))
    assert reader.rows(b"1 rows\nsymbol,close,day\nACME,1,2026-11-16\n") == [_Price("ACME", 1.0, dt.date(2026, 11, 16))]
    with pytest.raises(ControlTotalError):
        reader.frame(b"2 rows\nsymbol,close,day\nACME,1,2026-11-16\n")
    with pytest.raises(UnknownLayoutError, match=r"^the body has 1 row, not its 1 title and a header$"):
        reader.frame(b"1 rows\n")


def test_a_sheet_with_no_cells_is_empty() -> None:
    with pytest.raises(EmptyBodyError):
        fr.Reader(_Release, fr.Sheet()).frame(workbook({"S": []}))


@pytest.mark.parametrize("body", [b"", b" \n\t "], ids=["no bytes", "whitespace"])
@pytest.mark.parametrize("every", [False, True], ids=["a sheet", "sheet by sheet"])
def test_a_sheet_of_an_empty_body_is_empty(body: bytes, *, every: bool) -> None:
    """As every format's empty body is, where calamine refused it as no compound document (``Cfb error``)."""
    sheet = fr.Sheet(sheet=re.compile("S"), every=True) if every else fr.Sheet()
    with pytest.raises(EmptyBodyError, match=r"^the body is empty$"):
        fr.Reader(_Release, sheet).frame(body)


def test_a_long_table_s_record_and_keys_are_checked() -> None:
    reader = fr.Reader(
        _Reading, fr.Csv(), shape=fr.Long(keys=re.compile(r"[A-Z][a-z]{2}"), key_text=lambda m: m[0][:2])
    )
    assert reader.rows(b",Jan,Feb\nA,1,\n") == [_Reading("A", "Ja", 1.0), _Reading("A", "Fe", None)]
    with pytest.raises(UnknownLayoutError, match="twice"):
        reader.frame(b",Jan,Jab\nA,1,2\n")
    with pytest.raises(UnknownLayoutError, match="opens"):
        reader.frame(b"station,Jan\nA,1\n")


class _Keyed(msgspec.Struct, frozen=True):
    name: str
    key: str
    value: float | None


class _Typed(msgspec.Struct, frozen=True):
    name: str
    a: int
    b: float


@pytest.mark.parametrize(
    ("shape", "values"),
    [
        (lambda frame, _: frame, [1.0, 2.5, 3.0, 4.5]),  # an int and a float column: their supertype, a float
        (lambda frame, _: frame.with_columns(pl.col("a").cast(pl.String)), [1.0, 2.5, 3.0, 4.5]),
        (lambda frame, _: frame.with_columns(pl.lit(None).alias("a")), [None, 2.5, None, 4.5]),  # a Null column
    ],
)
def test_a_long_table_reads_keyed_columns_a_format_typed_each_its_own_way(
    shape: Callable[[pl.DataFrame, fx.ReadContext], pl.DataFrame], values: list[float | None]
) -> None:
    # A Derived format hands over typed columns, which unpivot read in their supertype, as Long still does.
    reader = fr.Reader(
        _Keyed, fr.Derived(inner=fr.Reader(_Typed, fr.Csv()), transform=shape), shape=fr.Long(keys=re.compile("[ab]"))
    )
    rows = reader.rows(b"name,a,b\nx,1,2.5\ny,3,4.5\n")
    assert [(row.name, row.key, row.value) for row in rows] == [
        (name, key, value)
        for (name, key), value in zip([("x", "a"), ("x", "b"), ("y", "a"), ("y", "b")], values, strict=True)
    ]


class _Underscored(msgspec.Struct, frozen=True):
    row: Annotated[str, Label("_row")]
    key_text: Annotated[str, Label("_key")]
    key: str
    value: float | None


@pytest.mark.parametrize("heading", ["*", "^a$", "^.*$", "a*", "(a)", "[b]"])
@pytest.mark.parametrize("by_key", [False, True])
def test_a_long_table_s_key_headings_are_its_text_not_patterns(heading: str, by_key: bool) -> None:  # noqa: FBT001
    # Each wide column is taken by its name as written: polars would read `*` as every column and `^a$` as a regex.
    reader = fr.Reader(_Keyed, fr.Csv(), shape=fr.Long(keys=re.compile(r".+"), by_key=by_key))
    rows = [(row.name, row.key, row.value) for row in reader.rows(f"name,{heading},b\nx,1,2\ny,3,\n".encode())]
    by_record = [("x", heading, 1.0), ("x", "b", 2.0), ("y", heading, 3.0), ("y", "b", None)]
    assert rows == ([by_record[0], by_record[2], by_record[1], by_record[3]] if by_key else by_record)


@pytest.mark.parametrize("label", ["^a$", "*", "^.*$"])
def test_a_label_polars_reads_as_a_pattern_names_its_own_column(label: str) -> None:
    # polars reads a column name of `*` as every column and `^...$` as a regex: each label is its column as written.
    class Row(msgspec.Struct, frozen=True):
        name: Annotated[str, Label(label)]
        n: Annotated[int, Label("n")]

    class LongRow(msgspec.Struct, frozen=True):
        name: Annotated[str, Label(label)]
        key: str
        value: float | None

    expected = [Row("x", 1)]
    assert fr.Reader(Row, fr.Csv()).rows(f"{label},n\nx,1\n".encode()) == expected
    assert fr.Reader(Row, fr.Csv(), table=fr.Header(header=fr.Named())).rows(f"n,{label}\n1,x\n".encode()) == expected
    unread = fr.Header(header=fr.Headers(unread=(f"{label}z", "^z$")))  # columns the header names, and the reader drops
    assert fr.Reader(Row, fr.Csv(), table=unread).rows(f"{label},n,{label}z,^z$\nx,1,q,r\n".encode()) == expected
    assert fr.Reader(Row, fr.Sheet()).rows(workbook({"S": [[label, "n"], ["x", 1]]})) == expected
    long = fr.Reader(LongRow, fr.Csv(), shape=fr.Long(keys=re.compile(r"\d{4}|\^b\$")))
    assert long.rows(f"{label},2001,^b$\nx,1,2\n".encode()) == [LongRow("x", "2001", 1.0), LongRow("x", "^b$", 2.0)]


def test_a_keyed_report_s_field_may_take_the_name_its_rows_numbers_took() -> None:
    # The report's long table numbered its rows in a column of a name a field could take (_number), dropped after.
    class Row(msgspec.Struct, frozen=True, gc=False):
        _number: str
        year: int
        value: str

    report = fr.Report(
        line=re.compile(r"(?P<_number>[a-z]+)\s+(?P<value>.*)"), framing=[re.compile(r"Name\s+(?P<year>.*)")]
    )
    keyed = fr.Keyed(cell=re.compile(r"x\d+", re.IGNORECASE), key_cell=re.compile(r"\d+"))
    reader = fr.Reader(Row, fr.Text(), table=report, shape=keyed)
    assert reader.rows(b"Name 2020 2021\nabc X1 x2\n") == [Row("abc", 2020, "X1"), Row("abc", 2021, "x2")]


def test_a_long_table_s_headings_may_be_any_text_its_own_rows_hold_no_column() -> None:
    # Record and key headings _row and _key, which the long table's own columns were named, read as any heading.
    reader = fr.Reader(_Underscored, fr.Csv(), shape=fr.Long(keys=re.compile(r"\d{4}|_row|_key")))
    assert reader.rows(b"_row,_key,2001,_row\na,b,1,2\n") == [
        _Underscored("a", "b", "2001", 1.0),
        _Underscored("a", "b", "_row", 2.0),
    ]


def test_a_layout_s_cells_and_rows() -> None:
    layout = fr.Layout(row_gap=14.0, slack=1.0)
    header = PdfLine(0, 700.0, tuple(zip([10.0, 11.0, 12.0, 30.0, 31.0], "As By", strict=True)))
    assert layout.edges(header, ["As", "By"]) == [10.0, 30.0]
    assert layout.edges(header, ["As", "Cz"]) is None
    row = PdfLine(0, 690.0, ((5.0, "x"), (29.5, "y"), (40.0, " ")))
    below, next_page = PdfLine(0, 600.0, ((10.0, "z"),)), PdfLine(1, 690.0, ((10.0, "w"),))
    assert layout.cells([row, PdfLine(0, 689.0, ())], [10.0, 30.0]) == ["x", "y"]
    assert layout.runs([header, row, below, next_page]) == [[header, row], [below], [next_page]]


def test_a_pdf_read_as_drawn_without_a_layout() -> None:
    class Line(msgspec.Struct, frozen=True):
        text: str

    class Lines:
        def records(
            self, lines: Sequence[PdfLine], layout: fr.Layout | None, read: fx.ReadContext
        ) -> list[Mapping[str, str]]:
            del read
            assert layout is None
            return [{"text": line.words} for line in lines]

    assert fr.Reader(Line, fr.Pdf(Lines())).rows(pdf(["one", "two"])) == [Line("one"), Line("two")]


class _Observation(msgspec.Struct, frozen=True):
    series_name: str
    time_period: Annotated[dt.date, Format("%Y-%m")]
    obs_value: float | None
    obs_status: str


def _message(*obs: bytes, name: bytes = b'SERIES_NAME="S1"') -> bytes:
    return (
        b"<message:MessageGroup " + sdmx.M + b" " + sdmx.X + b'><x:DataSet id="D" xmlns:k="urn:k">'
        b"<k:Series " + name + b">" + b"".join(obs) + b"</k:Series></x:DataSet></message:MessageGroup>"
    )


def _obs(period: bytes = b"2026-01", value: bytes = b"1.5", status: bytes = b"A") -> bytes:
    return b'<x:Obs TIME_PERIOD="' + period + b'" OBS_VALUE="' + value + b'" OBS_STATUS="' + status + b'"/>'


_SDMX_FORMAT = fr.Sdmx(
    data_set="D",
    root="message:MessageGroup",
    data_set_element="x:DataSet",
    series="k:Series",
    observation="x:Obs",
    annotations="x:Annotations",
    namespaces={"x": "urn:x", "k": "urn:k"},
)
_OBSERVATIONS = fr.Observations(statuses=("A", "M"), absent=("",))
_SDMX = fr.Reader(_Observation, _SDMX_FORMAT, shape=_OBSERVATIONS)


def test_an_sdmx_data_set_s_observations_with_their_status() -> None:
    assert _SDMX.rows(_message(_obs(), _obs(b"2026-02", b"", b"M"))) == [
        _Observation("S1", dt.date(2026, 1, 1), 1.5, "A"),
        _Observation("S1", dt.date(2026, 2, 1), None, "M"),
    ]


def test_an_sdmx_series_of_no_observations_is_no_row_between_two_that_hold_some() -> None:
    body = (
        b"<message:MessageGroup " + sdmx.M + b" " + sdmx.X + b'><x:DataSet id="D" xmlns:k="urn:k">'
        b'<k:Series SERIES_NAME="S1">' + _obs() + b'</k:Series><k:Series SERIES_NAME="S2"></k:Series>'
        b'<k:Series SERIES_NAME="S3">' + _obs(b"2026-02") + b"</k:Series></x:DataSet></message:MessageGroup>"
    )
    assert _SDMX.rows(body) == [
        _Observation("S1", dt.date(2026, 1, 1), 1.5, "A"),
        _Observation("S3", dt.date(2026, 2, 1), 1.5, "A"),
    ]


class _DayOrNone(msgspec.Struct, frozen=True):
    k: str
    d: Annotated[dt.date | None, Format("%Y-%m-%d")]


class _ZonedStamp(msgspec.Struct, frozen=True):
    k: str
    d: Annotated[dt.datetime, Format("%Y-%m-%d %H:%M", time_zone="UTC")]


@pytest.mark.parametrize(
    ("reader", "body"),
    [
        (fr.Reader(_DayOrNone, fr.Csv()), b"k,d\na,+10000-01-05\n"),  # read in the native core
        (fr.Reader(_ZonedStamp, fr.Csv()), b"k,d\na,+10000-01-05 00:00\n"),  # a zone's: read in polars
    ],
)
def test_a_date_of_a_year_past_9999_is_refused_as_no_date(reader: fr.Reader[typing.Any], body: bytes) -> None:
    # polars reads +10000 by %Y and writes it back so, but no date of Python's is in that year, as in the year 0.
    for read in (reader.frame, reader.rows):
        with pytest.raises(ReadError, match=r"cell '\+10000-01-05.*' is not a (date|time) written"):
            read(body)


class _Year(msgspec.Struct, frozen=True):
    year: Annotated[dt.date, Format("%Y")]


class _Quarter(msgspec.Struct, frozen=True):
    quarter: Annotated[dt.date, Format("%YQ%q", end=True)]


class _YearOrDay(msgspec.Struct, frozen=True):
    year: Annotated[dt.date, Format("%Y", alternatives=("%j/%Y",))]


@pytest.mark.parametrize(
    ("reader", "body", "written"),
    [
        (fr.Reader(_Year, fr.Csv()), b"year\n2026\n0000\n", "%Y"),  # read in the native core
        (fr.Reader(_Quarter, fr.Csv()), b"quarter\n2026Q4\n0000Q1\n", "%YQ%q"),
        (fr.Reader(_YearOrDay, fr.Csv()), b"year\n2026\n0000\n", "%Y or %j/%Y"),  # %j: read in polars
    ],
    ids=["year", "quarter", "polars"],
)
def test_a_period_of_the_year_0_is_refused_as_no_date(reader: fr.Reader[typing.Any], body: bytes, written: str) -> None:
    """A period's year is its four digits, 0000 too: the year 0, which no date of Python's is in, is refused, naming
    the cell, where the frame read 0000-01-01 and the rows raised a bare ``ValueError``.
    """
    cell = body.split(b"\n")[2].decode()
    for read in (reader.frame, reader.rows):
        with pytest.raises(ReadError, match=rf"cell '{cell}' is not a date written {written}: row 3$") as raised:
            read(body)
        assert raised.value.row == 3


@pytest.mark.parametrize("null_values", [["", "ND"], ["ND", "ND"]])
@pytest.mark.parametrize("cells", [[], [fr.Padded()]])
def test_a_reader_s_words_for_no_value_may_repeat_one_or_name_the_empty_cell(
    null_values: list[str], cells: list[fr.Padded]
) -> None:
    reader = fr.Reader(_DayOrNone, fr.Csv(), null_values=null_values, cells=cells)
    assert reader.rows(b"k,d\na,2020-01-05\nb,ND\nc,\n") == [
        _DayOrNone("a", dt.date(2020, 1, 5)),
        _DayOrNone("b", None),
        _DayOrNone("c", None),
    ]


@pytest.mark.parametrize(
    ("body", "words"),
    [
        (_message(_obs(status=b"X")), "status"),
        (_message(_obs(period=b"2026-1")), r"^the 'time_period' cell '2026-1' is not a date written %Y-%m: row 1$"),
        (_message(_obs(value=b"1e5")), "not a number"),
        (_message(_obs(value=b"1", status=b"M")), "no-value marker"),
        (_message(_obs(), name=b'NAME="S1"'), "carries no SERIES_NAME"),
        (_message(b'<x:Obs TIME_PERIOD="2026-01" OBS_STATUS="A"/>'), "carries other than"),
    ],
)
def test_an_sdmx_observation_out_of_its_form_raises(body: bytes, words: str) -> None:
    with pytest.raises(ReadError, match=words):
        _SDMX.frame(body)


class _Observed(msgspec.Struct, frozen=True, gc=False):
    time_period: dt.date
    obs_value: float | None
    obs_status: str


@pytest.mark.parametrize(
    ("row", "message", "label"),
    [
        (b"2026-01-03,NaN,X", "has no status of its code list", "obs_status"),
        (b"2026-01-03,1e5,A", "is not a number", "obs_value"),
        (b"2026-01-03,1,M", "is not the format's no-value marker", "obs_value"),
    ],
    ids=["status", "number", "marker"],
)
def test_an_observation_out_of_its_form_names_its_body_row_and_column(row: bytes, message: str, label: str) -> None:
    observations = fr.Observations(statuses=["A", "M"], absent=["NaN"])
    reader = fr.Reader(_Observed, fr.Csv(), shape=observations)
    body = b"time_period,obs_value,obs_status\n2026-01-02,1.5,A\n" + row + b"\n"
    with pytest.raises(ReadError) as caught:
        reader.rows(body)
    period, value, status = row.decode().split(",")
    observation = {"time_period": period, "obs_value": value, "obs_status": status}
    assert (str(caught.value), caught.value.row, caught.value.label) == (
        f"the observation {observation} in the body {message}: row 3",
        3,
        label,
    )


def test_observations_read_no_period_so_a_struct_may_hold_none() -> None:
    class Unperiodic(msgspec.Struct, frozen=True, gc=False):
        obs_value: float | None
        obs_status: str

    reader = fr.Reader(Unperiodic, fr.Csv(), shape=fr.Observations(statuses=["A", "M"], absent=[""]))
    assert reader.rows(b"obs_value,obs_status\n1.5,A\n,M\n") == [Unperiodic(1.5, "A"), Unperiodic(None, "M")]


def test_a_derived_format_reads_another_reader_s_frame_and_its_context() -> None:
    inner = fr.Reader(_Stamped, fr.Csv(separator="|"), table=fr.Trailer(re.compile(r"(?P<stamp>\d{8})")))

    class Count(msgspec.Struct, frozen=True):
        rows: int
        stamp: str

    def shape(frame: pl.DataFrame, read: fx.ReadContext) -> pl.DataFrame:
        return pl.DataFrame({"rows": [str(frame.height)], "stamp": [read.matches["trailer"][0]]})

    reader = fr.Reader(Count, fr.Derived(inner=inner, transform=shape))
    assert reader.rows(b"symbol\nACME\nBETA\n20261116\n") == [Count(2, "20261116")]


class _Security(msgspec.Struct, frozen=True):
    cusip: str
    shares: int
    held: bool
    since: dt.date | None


_SECURITIES = fr.Reader(_Security, fr.Sheet())


def test_a_sheet_s_cells_are_read_as_the_kind_the_workbook_stored() -> None:
    body = workbook({"S": [["cusip", "shares", "held", "since"], ["037833100", 7, True, dt.date(2026, 1, 2)]]})
    assert _SECURITIES.rows(body) == [_Security("037833100", 7, held=True, since=dt.date(2026, 1, 2))]
    text = workbook({"S": [["cusip", "shares", "held", "since"], ["037833100", 7, "false", "2026-01-02"]]})
    assert _SECURITIES.rows(text) == [_Security("037833100", 7, held=False, since=dt.date(2026, 1, 2))]


@pytest.mark.parametrize(
    ("cells", "words"),
    [
        ([37833100, 7, True, None], "not a text cell: mark the field AsWritten"),
        (["037833100", "7", True, None], "not a number cell"),
        (["037833100", 7.5, True, None], "not a whole number"),
        (["037833100", 7, 1, None], "not a boolean or text cell"),
        (["037833100", 7, True, 46000], "not a date cell or text"),
    ],
)
def test_a_sheet_s_cell_of_another_kind_than_its_field_reads_is_refused(cells: list[Cell], words: str) -> None:
    body = workbook({"S": [["cusip", "shares", "held", "since"], cells]})
    with pytest.raises(ReadError, match=f"{words}.*: row 2"):
        _SECURITIES.frame(body)


def test_a_number_cell_reads_as_text_where_the_field_is_as_written() -> None:
    class Code(msgspec.Struct, frozen=True):
        code: Annotated[str, AsWritten()]

    assert fr.Reader(Code, fr.Sheet()).rows(workbook({"S": [["code"], [12345], ["A1"]]})) == [Code("12345"), Code("A1")]


def test_a_sheet_s_moment_cell_is_its_value_and_its_text_is_read_by_its_format() -> None:
    class Stamp(msgspec.Struct, frozen=True):
        at: Annotated[dt.datetime, Format("%Y-%m-%d %H:%M")]
        flag: Annotated[bool, Flag(true="Y", false="N")]

    body = workbook({"S": [["at", "flag"], [dt.date(2026, 1, 2), "Y"], ["2026-01-03 09:30", True]]})
    assert fr.Reader(Stamp, fr.Sheet()).rows(body) == [
        Stamp(dt.datetime(2026, 1, 2), flag=True),
        Stamp(dt.datetime(2026, 1, 3, 9, 30), flag=True),
    ]


def test_a_sheet_s_moment_field_of_no_format_reads_its_moment_cells_alone() -> None:
    class Stamp(msgspec.Struct, frozen=True):
        at: dt.datetime
        until: dt.time | None

    reader = fr.Reader(Stamp, fr.Sheet())
    body = workbook({"S": [["at", "until"], [dt.date(2026, 1, 2), dt.time(16)], [dt.date(2026, 1, 3), None]]})
    assert reader.rows(body) == [Stamp(dt.datetime(2026, 1, 2), dt.time(16)), Stamp(dt.datetime(2026, 1, 3), None)]
    with pytest.raises(ReadError, match="'at' cell '2026-01-03 09:30' is not a date cell: its field names no Format"):
        reader.frame(workbook({"S": [["at", "until"], ["2026-01-03 09:30", None]]}))

    class Keyed(msgspec.Struct, frozen=True):
        until: dt.time
        at: dt.datetime
        value: float

    long = fr.Reader(Keyed, fr.Sheet(), shape=fr.Long(keys=re.compile(".+")))
    with pytest.raises(ReadError, match="no Format"):  # a long table's key is its header's text
        long.frame(workbook({"S": [["until", "2026-01-02"], [dt.time(16), 1.5]]}))


def test_a_sheet_s_number_cell_under_a_formatted_date_is_its_digits_in_that_format() -> None:
    class Expiry(msgspec.Struct, frozen=True):
        month: Annotated[dt.date, Format("%Y%m")]

    reader = fr.Reader(Expiry, fr.Sheet())
    assert reader.rows(workbook({"S": [["month"], [198803], ["198804"]]})) == [
        Expiry(dt.date(1988, 3, 1)),
        Expiry(dt.date(1988, 4, 1)),
    ]
    with pytest.raises(ReadError, match=r"'month' cell '1988\.5'"):
        reader.frame(workbook({"S": [["month"], [1988.5]]}))
    with pytest.raises(ReadError, match="'month' cell 'true' is not a date cell or text"):
        reader.frame(workbook({"S": [["month"], [True]]}))


def test_a_sheet_s_number_cell_that_is_a_word_for_none_holds_none() -> None:
    class Surprise(msgspec.Struct, frozen=True):
        mps: float | None

    xlsx = workbook({"S": [["mps"], [0.5], [float("nan")]]})  # a number cell, its text NaN
    assert fr.Reader(Surprise, fr.Sheet(), null_values=["NaN"]).rows(xlsx) == [Surprise(0.5), Surprise(None)]


class _Charted(msgspec.Struct, frozen=True):
    month: str
    rate: Annotated[float | None, NumberText()]
    count: Annotated[int | None, NumberText()]


class _Unmarked(msgspec.Struct, frozen=True):
    month: str
    rate: float | None
    count: int | None


@pytest.mark.parametrize(
    ("cell", "words"),
    [
        ("1e3", "'rate' cell '1e3' is not a number"),
        ("nan", "'rate' cell 'nan' is not a number"),
        ("+5", "'rate' cell '\\+5' is not a number"),
        (True, "'rate' cell 'true' is not a number cell"),
    ],
)
def test_a_number_text_field_reads_a_sheet_s_text_cell_as_its_number_strictly(cell: Cell, words: str) -> None:
    reader = fr.Reader(_Charted, fr.Sheet(), cells=[fr.Padded()], null_values=["NA"])
    body = workbook(
        {
            "S": [
                ["month", "rate", "count"],
                [" 1988m1", " 1.03", "9007199254740993"],
                ["1988m2", 0.6, 7],
                ["1988m3", "  NA", None],
            ]
        }
    )
    assert reader.rows(body) == [
        _Charted("1988m1", 1.03, 9007199254740993),
        _Charted("1988m2", 0.6, 7),
        _Charted("1988m3", None, None),
    ]
    with pytest.raises(ReadError, match=f"{words}: row 2"):
        reader.frame(workbook({"S": [["month", "rate", "count"], ["1988m1", cell, 1]]}))
    with pytest.raises(ReadError, match=r"'count' cell '1\.5' is not a whole number: row 2"):
        reader.frame(workbook({"S": [["month", "rate", "count"], ["1988m1", 1.0, "1.5"]]}))
    with pytest.raises(ReadError, match=r"'rate' cell '1\.03' is not a number cell: row 2"):  # not without NumberText
        fr.Reader(_Unmarked, fr.Sheet()).frame(workbook({"S": [["month", "rate", "count"], ["1988m1", "1.03", 1]]}))


class _Erratum(msgspec.Struct, frozen=True):
    week: dt.date
    series: str
    value: float


def test_a_noted_table_ends_at_its_notes_and_refuses_a_row_among_them() -> None:
    reader = fr.Reader(_Erratum, fr.Sheet(), table=fr.Noted(header_row=3))
    rows = [["Appendix E"], ["As of 2026-11-18"], ["week", "series", "value"], [dt.date(2026, 1, 2), "WCESTUS1", 1.5]]
    notes = [[None], ["Source: EIA"], ["Notes:"]]
    assert reader.rows(workbook({"S": [*rows, *notes]})) == [_Erratum(dt.date(2026, 1, 2), "WCESTUS1", 1.5)]
    lost = workbook({"S": [*rows, *notes, [dt.date(2026, 1, 9), "WCESTUS1", 2.5]]})
    with pytest.raises(ReadError, match="row 8 holds a cell past its first column under the table, ending at row 5"):
        reader.frame(lost)
    csv = b"week,series,value\n2026-01-02,WCESTUS1,1.5\n\nSource: EIA\n"
    assert fr.Reader(_Erratum, fr.Csv(), table=fr.Noted()).rows(csv) == [_Erratum(dt.date(2026, 1, 2), "WCESTUS1", 1.5)]


def test_a_noted_table_s_header_is_a_row_of_the_grid() -> None:
    blank: typing.Any = "blank"
    with pytest.raises(LayoutError, match="the header row 0 is no row"):
        fr.Noted(header_row=0)
    with pytest.raises(LayoutError, match="a bare row or an undated one"):
        fr.Noted(ends=blank)
    with pytest.raises(UnknownLayoutError, match="the body has 2 rows, and its header is row 3"):
        fr.Reader(_Erratum, fr.Csv(), table=fr.Noted(header_row=3)).frame(b"a\nb\n")

    class Single(msgspec.Struct, frozen=True):
        name: str

    with pytest.raises(ReadError):  # a row of one column holds nothing past it: every row is a note
        fr.Reader(Single, fr.Csv(), table=fr.Noted()).frame(b"name\na\n")


class TestRowsCountAsTheFileNumbersThem:
    """``header_row`` and ``skip`` count the file's rows as an error numbers them: a row over two lines counts two."""

    class Pair(msgspec.Struct, frozen=True, gc=False):
        a: str
        b: int

    #: A title row whose quoted cell runs over lines 1 and 2, the header in row 3, a row in row 4.
    body = b'"title\nover two lines",x\na,b\nq,1\n'

    @pytest.mark.parametrize("table", [fr.Header(header_row=3), fr.Cut(header_row=3), fr.Noted(header_row=3)])
    def test_a_header_row_is_the_row_an_error_calls_it(self, table: fx.TableFinder) -> None:
        assert fr.Reader(self.Pair, fr.Csv(), table=table).rows(self.body) == [self.Pair("q", 1)]

    @pytest.mark.parametrize("table", [fr.Header(header_row=2), fr.Cut(header_row=2), fr.Noted(header_row=2)])
    def test_a_header_row_no_row_starts_at_is_refused(self, table: fx.TableFinder) -> None:
        within = r"^no row starts at row 2, the header's: row 1 runs over the lines 1 to 2$"
        with pytest.raises(UnknownLayoutError, match=within) as raised:
            fr.Reader(self.Pair, fr.Csv(), table=table).rows(self.body)
        assert raised.value.row == 1

    def test_a_cut_s_rows_over_its_header_are_rows_above_it_and_its_errors_name_its_row(self) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^the 2 rows over the header do not fit above its row 3$"):
            fr.Reader(self.Pair, fr.Csv(), table=fr.Cut(header_row=3, above=2)).rows(self.body)
        alike = b'"t\nt",x\ng,g\na,a\nq,1\n'  # the header in row 4, the third row of the grid
        with pytest.raises(UnknownLayoutError, match="heads two columns alike") as raised:
            fr.Reader(self.Pair, fr.Csv(), table=fr.Cut(header_row=4, above=1)).rows(alike)
        assert raised.value.row == 4
        with pytest.raises(UnknownLayoutError, match="leaves two cells empty") as raised:
            fr.Reader(self.Pair, fr.Csv(), table=fr.Cut(header_row=3)).rows(b'"t\nt",x\na,,,b\nq,1,,2\n')
        assert raised.value.row == 3

    def test_skip_drops_the_rows_numbered_up_to_it(self) -> None:
        class Ticker(msgspec.Struct, frozen=True, gc=False):
            symbol: str

        body = b'"title\nover two lines"\nAAA\nBBB\n'  # the title is row 1, AAA row 3
        for skip, symbols in ((1, ["AAA", "BBB"]), (2, ["AAA", "BBB"]), (3, ["BBB"])):
            rows = fr.Reader(Ticker, fr.Csv(), table=fr.Headerless(skip=skip)).rows(body)
            assert [row.symbol for row in rows] == symbols, skip

    def test_a_section_s_rows_count_from_its_first(self) -> None:
        sections = fr.Sectioned(re.compile("# .*"), at=1, count=2, table=fr.Header(header_row=2))
        body = b"# one\na,b\nq,1\n# two\na,b\nr,2\n"
        assert fr.Reader(self.Pair, fr.Csv(), table=sections).rows(body) == [self.Pair("r", 2)]

    @pytest.mark.parametrize("table", [fr.Noted(), fr.Noted(ends="undated"), fr.Cut()])
    def test_an_empty_sheet_has_no_header_row(self, table: fx.TableFinder) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^the body has 0 rows, and its header is row 1$"):
            fr.Reader(self.Pair, fr.Sheet(), table=table).rows(workbook({"S": []}))


def test_a_dated_table_runs_while_its_first_cell_is_a_date_cell() -> None:
    class Level(msgspec.Struct, frozen=True):
        day: dt.date
        level: float | None

    reader = fr.Reader(Level, fr.Sheet(), table=fr.Noted(ends="undated"))
    body = workbook({"S": [["day", "level"], [dt.date(2026, 1, 2), 1.0], [dt.date(2026, 1, 3), None], ["Source: Fed"]]})
    assert reader.rows(body) == [Level(dt.date(2026, 1, 2), 1.0), Level(dt.date(2026, 1, 3), None)]
    with pytest.raises(ReadError, match="row 3 holds a cell past its first column under the table, ending at row 3"):
        reader.frame(workbook({"S": [["day", "level"], [dt.date(2026, 1, 2), 1.0], ["2026-01-03", 2.0]]}))
    with pytest.raises(LayoutError, match="a sheet's"):  # when the reader is built
        fr.Reader(Level, fr.Csv(), table=fr.Noted(ends="undated"))


def test_a_table_beside_others_reads_its_own_columns_alone() -> None:
    reader = fr.Reader(_Erratum, fr.Sheet(), table=fr.Beside())
    rows = [["week", "series", "value", None, "Notes"], [dt.date(2026, 1, 2), "WCESTUS1", 1.5, None, True]]
    assert reader.rows(workbook({"S": rows})) == [_Erratum(dt.date(2026, 1, 2), "WCESTUS1", 1.5)]
    with pytest.raises(ReadError, match="row 3 is empty"):  # a cell beside a table is no row of it
        reader.frame(workbook({"S": [*rows, [None, None, None, None, "Revised"]]}))
    placed = fr.Reader(_Erratum, fr.Sheet(), table=fr.Beside(at=[1, 3, 4]))
    shifted = [["key", "week", None, "series", "value"], [7, dt.date(2026, 1, 2), "x", "WCESTUS1", 1.5]]
    assert placed.rows(workbook({"S": shifted})) == [_Erratum(dt.date(2026, 1, 2), "WCESTUS1", 1.5)]
    noted = fr.Reader(_Erratum, fr.Sheet(), table=fr.Beside(table=fr.Noted()))
    body = workbook({"S": [*rows, ["Source: EIA", None, None, None, "more"]]})
    assert noted.rows(body) == [_Erratum(dt.date(2026, 1, 2), "WCESTUS1", 1.5)]
    titled = fr.Reader(_Erratum, fr.Sheet(), table=fr.Beside(table=fr.Header(header_row=2)))
    assert titled.rows(workbook({"S": [["Weekly", None, None, None, "x"], *rows]})) == [
        _Erratum(dt.date(2026, 1, 2), "WCESTUS1", 1.5)
    ]
    with pytest.raises(UnknownLayoutError, match="the body has 1 row, and its header is row 2"):
        titled.frame(workbook({"S": [["Weekly", None, "x"]]}))
    with pytest.raises(UnknownLayoutError, match="the sheet has 3 columns, and the table's column 3"):
        placed.frame(workbook({"S": [["key", "week", "series"]]}))
    with pytest.raises(LayoutError, match="a sheet's"):  # when the reader is built
        fr.Reader(_Erratum, fr.Csv(), table=fr.Beside())


@pytest.mark.parametrize("at", [[], [-1], [0, 0]])
def test_a_table_s_columns_are_distinct_places(at: list[int]) -> None:
    with pytest.raises(LayoutError, match="distinct places from 0"):
        fr.Beside(at=at)
    with pytest.raises(LayoutError, match="the header row 0 is no row"):
        fr.Header(header_row=0)


class _Described(msgspec.Struct, frozen=True, gc=False):
    table: str
    column: Annotated[int, fr.Numbered(of="table")]
    series: str
    unit: str


_DESCRIBED_TABLE = fr.Given({"table": "F101"}, table=fr.Headerless(fields=["series", "unit"]))
_DESCRIBED = fr.Reader(_Described, fr.Csv(separator="\t", quote=None), table=_DESCRIBED_TABLE)


def test_a_headerless_file_s_rows_are_its_fields_given_and_numbered() -> None:
    described = [_Described("F101", 1, "FL1", "usd"), _Described("F101", 2, "FL2", "pct")]
    assert _DESCRIBED.rows(b"FL1\tusd\nFL2\tpct\n") == described
    with pytest.raises(RaggedRowError, match="row 2 has 3 fields, not the file's 2"):
        _DESCRIBED.frame(b"FL1\tusd\nFL2\tpct\tx\n")
    sheet = fr.Reader(_Described, fr.Sheet(), table=_DESCRIBED_TABLE)
    assert sheet.rows(workbook({"S": [["FL1", "usd"], ["FL2", "pct"]]})) == described
    with pytest.raises(ReadError, match="the \\['unit'\\] columns have an empty cell"):
        sheet.frame(workbook({"S": [["FL1", "usd"], ["FL2"]]}))
    with pytest.raises(RaggedRowError, match="row 2 holds a cell right of the table's last column"):
        sheet.frame(workbook({"S": [["FL1", "usd"], ["FL2", "pct", "x"]]}))


class _GivenAt(msgspec.Struct, frozen=True, gc=False):
    at: dt.datetime | None
    series: str
    unit: str | None


def test_a_headerless_sheet_s_columns_are_its_fields_no_stage_states() -> None:
    given = fr.Given({"at": None}, table=fr.Headerless())
    assert (type(given.stated), given.stated) == (frozenset, frozenset({"at"}))  # its annotation's kind, no set
    reader = fr.Reader(_GivenAt, fr.Sheet(), table=given)
    rows = [_GivenAt(None, "FL1", None), _GivenAt(None, "FL2", None)]
    assert reader.rows(workbook({"S": [["FL1"], ["FL2"]]})) == rows
    with pytest.raises(UnknownLayoutError, match=r"^the header \['table', 'column', 'series', 'unit'\] is not \["):
        fr.Reader(_Described, fr.Csv()).frame(
            b"table,column,series,unit\nF,1,FL1,usd\n"
        )  # no cell holds a numbered field


def test_a_csv_header_opening_with_a_space_is_refused() -> None:
    class Named(msgspec.Struct, frozen=True):
        name: str
        n: int

    with pytest.raises(ReadError):
        fr.Reader(Named, fr.Csv()).frame(b" name,n\na,1\n")


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: fr.Headerless(fields=[]), "distinct fields"),
        (lambda: fr.Reader(_Described, fr.Csv(), table=fr.Headerless(fields=["nope"])).frame(b"a\n"), "no fields"),
        (lambda: fr.Reader(_Described, fr.Csv(), table=fr.Given({"nope": "x"})), r"states \['nope'\], which are no"),
    ],
)
def test_a_headerless_given_or_numbered_field_is_the_row_s(build: typing.Callable[[], object], message: str) -> None:
    with pytest.raises(LayoutError, match=message):
        build()


def test_a_sheet_s_header_runs_to_its_last_filled_cell() -> None:
    with pytest.raises(EmptyBodyError):
        _SECURITIES.frame(workbook({"S": [["cusip", "shares", "held", "since"]]}))
    assert fr.Reader(_Release, fr.Sheet()).rows(workbook({"S": [["Date", "First", None], ["2026:Q1", 1.5]]})) == [
        _Release(dt.date(2026, 1, 1), 1.5)
    ]


def _member(name: str) -> zipfile.ZipInfo:
    """Return the entry of a test zip's member *name*, written at one time: the zip's bytes are the same every run."""
    return zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))


def _zipped(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(_member(name), data, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


def test_a_zip_source_streams_its_member_to_the_format_and_notes_its_name() -> None:
    reader = fr.Reader(_Price, fr.Csv(), source=fr.Zip(re.compile(r"prices_\d+\.csv")))
    body = _zipped({"readme.txt": b"x", "prices_1.csv": b"symbol,close,day\nACME,1.5,2026-11-16\n"})
    frame, read = fx.frame_and_context(reader, body)
    assert frame.height == 1
    assert read.member == "prices_1.csv"
    with pytest.raises(UnknownLayoutError, match="0 members"):
        reader.frame(_zipped({"readme.txt": b"x"}))
    with pytest.raises(CorruptArchiveError):
        reader.frame(b"not a zip")


def test_a_zip_s_member_named_by_a_str_is_the_member_of_that_whole_name() -> None:
    body = _zipped({"prices.csv.bak": b"x", "prices.csv": b"symbol,close,day\nACME,1.5,2026-11-16\n"})
    assert fr.Reader(_Price, fr.Csv(), source=fr.Zip("prices.csv")).rows(body) == [
        _Price("ACME", 1.5, dt.date(2026, 11, 16))
    ]
    with pytest.raises(UnknownLayoutError, match=r"^the zip holds 0 members named 'prices\.cs\.', not one: "):
        fr.Reader(_Price, fr.Csv(), source=fr.Zip("prices.cs.")).frame(body)  # a name's dot is no pattern's
    bare = fr.Reader(_Price, fr.Csv(), source=fr.Zip("prices.csv", bare=True))
    assert bare.rows(b"symbol,close,day\nACME,1.5,2026-11-16\n") == bare.rows(body)
    with pytest.raises(LayoutError, match=r"^a zip read member by member names its members by a pattern, not 'x'$"):
        fr.Zip("x", every=True)


def test_an_sdmx_message_streams_from_a_zip_and_its_faults_are_named() -> None:
    reader = fr.Reader(
        _Observation,
        _SDMX_FORMAT,
        shape=_OBSERVATIONS,
        source=fr.Zip(re.compile(r".*\.xml")),
    )
    assert reader.rows(_zipped({"D.xml": _message(_obs())})) == [_Observation("S1", dt.date(2026, 1, 1), 1.5, "A")]
    with pytest.raises(TruncatedFileError):
        reader.frame(_zipped({"D.xml": _message(_obs())[:-40]}))
    with pytest.raises(UnknownLayoutError, match="holds no D data set"):
        reader.frame(_zipped({"D.xml": _message(_obs()).replace(b'id="D"', b'id="E"')}))
    with pytest.raises(LayoutError, match="prefix"):
        fr.Sdmx(
            data_set="D",
            root="message:MessageGroup",
            data_set_element="y:DataSet",
            series="k:Series",
            observation="x:Obs",
            annotations="x:A",
        )


def test_a_zip_member_too_large_or_that_will_not_inflate_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = fr.Reader(_Price, fr.Csv(), source=fr.Zip(re.compile(r"x\.csv")))
    for body in HOSTILE.values():
        with pytest.raises(ReadError):
            reader.frame(body)
    monkeypatch.setattr("flatread._stages._INFLATED_MAX", 4)
    with pytest.raises(ReadError, match="inflates to"):
        reader.frame(_zipped({"x.csv": b"symbol,close,day\n"}))


_CSV = b"symbol,close,day\nACME,1.5,2026-11-16\n"


def _three_deep(inner: bytes) -> bytes:
    """Return a zip holding ``b.zip``, which holds *inner* as ``c.zip``: the zip ``data.csv`` is read from."""
    return _zipped({"b.zip": _zipped({"c.zip": inner, "readme.txt": b"x"})})


def _stored(name: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(_member(name), data)  # stored: its bytes are the member's, to damage
    return out.getvalue()


class TestAZipInAZip:
    """``Zip(member, source=Zip(...))``: a zip's member, read from a zip another zip holds, as deep as they are."""

    _READER = fr.Reader(_Price, fr.Csv(), source=fr.Zip("data.csv", source=fr.Zip("c.zip", source=fr.Zip("b.zip"))))

    def test_a_zip_in_a_zip_in_a_zip_reads_its_member_and_notes_its_path(self) -> None:
        body = _three_deep(_zipped({"data.csv": _CSV}))
        assert self._READER.rows(body) == [_Price("ACME", 1.5, dt.date(2026, 11, 16))]
        assert fx.frame_and_context(self._READER, body)[1].member == "b.zip/c.zip/data.csv"

    @pytest.mark.parametrize(
        ("body", "error", "member"),
        [
            (
                _three_deep(_zipped({"data.csv": _CSV.replace(b"1.5", b"x")})),
                ReadError("the 'close' cell 'x' is not a number: row 2"),
                "b.zip/c.zip/data.csv",
            ),
            (
                _three_deep(_stored("data.csv", _CSV).replace(b"1.5", b"2.5")),
                CorruptArchiveError(
                    "the zip's 'b.zip/c.zip/data.csv' will not inflate: Bad CRC-32 for file 'data.csv'"
                ),
                "b.zip/c.zip/data.csv",
            ),
            (
                _three_deep(_zipped({"other.csv": _CSV})),
                UnknownLayoutError("the zip's 'b.zip/c.zip' holds 0 members named 'data.csv', not one: ['other.csv']"),
                "b.zip/c.zip",
            ),
            (
                _three_deep(b"not a zip"),
                CorruptArchiveError("the zip's 'b.zip/c.zip' is not a zip: File is not a zip file"),
                "b.zip/c.zip",
            ),
            (
                _zipped({"b.zip": _zipped({"d.zip": b""})}),
                UnknownLayoutError("the zip's 'b.zip' holds 0 members named 'c.zip', not one: ['d.zip']"),
                "b.zip",
            ),
            (
                _zipped({"a.zip": b""}),
                UnknownLayoutError("the zip holds 0 members named 'b.zip', not one: ['a.zip']"),
                None,
            ),
        ],
        ids=["a cell", "a damaged member", "no member", "no zip", "no zip in the zip", "no zip in the body"],
    )
    def test_an_error_names_the_member_of_each_zip_it_is_in(
        self, body: bytes, error: ReadError, member: str | None
    ) -> None:
        with pytest.raises(ReadError) as caught:
            self._READER.rows(body)
        assert (type(caught.value), str(caught.value), caught.value.member) == (type(error), str(error), member)

    def test_a_member_past_the_cap_or_a_zip_of_another_count_is_named_by_its_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        counted = fr.Reader(_Price, fr.Csv(), source=fr.Zip("data.csv", members=1, source=fr.Zip("c.zip")))
        with pytest.raises(UnknownLayoutError, match=r"^the zip's 'c\.zip' holds \['data\.csv', 'x'\], not 1 member$"):
            counted.rows(_zipped({"c.zip": _zipped({"data.csv": _CSV, "x": b""})}))
        tall = _CSV + b"BETA,2.5,2026-11-16\n" * 500  # deflated, each zip holding it far smaller than it is
        monkeypatch.setattr("flatread._stages._INFLATED_MAX", 1000)
        with pytest.raises(ReadError, match=rf"^the zip's 'b\.zip/c\.zip/data\.csv' inflates to {len(tall)} bytes"):
            self._READER.rows(_three_deep(_zipped({"data.csv": tall})))

    def test_a_bare_zip_reads_the_file_its_source_opens_zipped_or_not(self) -> None:
        reader = fr.Reader(_Price, fr.Csv(), source=fr.Zip("data.csv", bare=True, source=fr.Zip("inner.zip")))
        rows = [_Price("ACME", 1.5, dt.date(2026, 11, 16))]
        assert reader.rows(_zipped({"inner.zip": _zipped({"data.csv": _CSV})})) == rows
        assert reader.rows(_zipped({"inner.zip": _CSV})) == rows
        with pytest.raises(CorruptArchiveError, match=r"^the zip's 'inner\.zip' is a zip that will not open: "):
            reader.rows(_zipped({"inner.zip": _zipped({"data.csv": _CSV})[:40]}))

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (
                lambda: fr.Zip("data.csv", source=fr.Zip(re.compile(r".*\.zip"), every=True)),
                r"^a Zip opens one zip, and a source read part by part opens several$",
            ),
            (
                lambda: fr.Zip(re.compile(r".*\.csv"), every=True, source=fr.Zip("inner.zip")),
                r"^a zip read member by member is the body: every takes no source$",
            ),
            (
                lambda: fr.Zip("data.csv", source=fr.Csv()),  # ty: ignore[invalid-argument-type] (no source, refused)
                r"^Csv\(.*\) is no source: it has no open\(\)$",
            ),
            (
                lambda: fr.Zip("data.csv", source=fr.Transcoded(["cp1252"])),
                (
                    r"^a Zip reads a zip's bytes, which are no text, and a Transcoded source under it decodes them as"
                    r" text: Transcoded\(encodings, source=Zip\(\.\.\.\)\) decodes the member$"
                ),
            ),
            (
                lambda: fr.Zip("data.csv", source=fr.Zip("inner.zip", source=fr.Transcoded(["cp1252"]))),
                r"^a Zip reads a zip's bytes, which are no text",
            ),
            (
                lambda: fr.Zip("data.csv", source=fr.Transcoded(["cp1252"], source=fr.Zip("inner.zip"))),
                r"^a Zip reads a zip's bytes, which are no text",
            ),
        ],
        ids=[
            "a source read in parts",
            "every",
            "no source",
            "a Transcoded",
            "a Transcoded under the zip it is in",
            "a Transcoded of a member",
        ],
    )
    def test_a_source_no_one_zip_is_opened_from_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()


_ROOT = b"<message:MessageGroup " + sdmx.M + b" " + sdmx.X + b">"
_SERIES = b'<k:Series SERIES_NAME="S1">' + _obs() + b"</k:Series>"


def _sets(inside: bytes) -> bytes:
    return _ROOT + inside + b"</message:MessageGroup>"


def _set(name: bytes, inside: bytes) -> bytes:
    return b'<x:DataSet id="' + name + b'" xmlns:k="urn:k">' + inside + b"</x:DataSet>"


def test_an_sdmx_message_reads_its_data_set_among_others() -> None:
    body = _sets(_set(b"E", _SERIES) + _set(b"D", _SERIES))
    assert _SDMX.rows(body) == [_Observation("S1", dt.date(2026, 1, 1), 1.5, "A")]


#: A message whose data sets write their ids as ``datasetID``, the second an ``id`` too, which is no id of its own.
_BY_DATASET_ID = _sets(
    _set(b"E", _SERIES).replace(b'id="E"', b'datasetID="E"')
    + _set(b"D", _SERIES).replace(b'id="D"', b'id="E" datasetID="D"')
)


def test_an_sdmx_data_set_is_the_one_whose_id_attribute_is_its_name() -> None:
    reader = fr.Reader(_Observation, dataclasses.replace(_SDMX_FORMAT, id_attribute="datasetID"), shape=_OBSERVATIONS)
    assert reader.rows(_BY_DATASET_ID) == [_Observation("S1", dt.date(2026, 1, 1), 1.5, "A")]


def test_an_sdmx_data_set_named_by_another_attribute_is_none_the_default_finds() -> None:
    with pytest.raises(UnknownLayoutError, match=r"^the body holds no D data set; it holds \['', 'E'\]$"):
        _SDMX.rows(_BY_DATASET_ID)  # its id_attribute, "id" by default, reads the first as none and the second as E


@pytest.mark.parametrize(
    ("body", "error", "words"),
    [
        (_message(_obs()).replace(b"message:MessageGroup", b"message:Other"), UnknownLayoutError, "the root of"),
        (_sets(b'<k:Series xmlns:k="urn:k"/>' + _set(b"D", _SERIES)), UnknownLayoutError, "outside any"),
        (_sets(_set(b"D", _SERIES.replace(b"</k:Series>", b"<x:Junk/></k:Series>"))), UnknownLayoutError, "other"),
        (_sets(_set(b"D", _SERIES) + b"<x:Junk/>"), UnknownLayoutError, "after its last"),
        (_sets(_set(b"D", b"")), ReadError, "holds no series"),
    ],
)
def test_an_sdmx_message_out_of_its_layout_raises(body: bytes, error: type[ReadError], words: str) -> None:
    with pytest.raises(error, match=words):
        _SDMX.frame(body)


def test_an_observation_s_period_is_its_field_s_to_read_a_quarter_too() -> None:
    class Quarterly(msgspec.Struct, frozen=True):
        series_name: str
        time_period: Annotated[dt.date, Format("%YQ%q")]
        obs_value: float | None
        obs_status: str

    reader = fr.Reader(Quarterly, _SDMX_FORMAT, shape=_OBSERVATIONS)
    assert reader.rows(_message(_obs(period=b"2026Q2"))) == [Quarterly("S1", dt.date(2026, 4, 1), 1.5, "A")]
    with pytest.raises(ReadError, match=r"^the 'time_period' cell '2026Q5' is not a date written %YQ%q: row 1$"):
        reader.rows(_message(_obs(period=b"2026Q5")))
    with pytest.raises(ReadError, match=r"^the observation .* has no status of its code list: row 1$"):
        reader.rows(_message(_obs(period=b"2026Q5", status=b"Z")))  # the observation's own rule, before its period


def test_an_observation_s_number_is_a_pattern_it_fullmatches() -> None:
    shape = fr.Observations(statuses=("A",), absent=("",), number=re.compile(r"[0-9]+"))
    reader = fr.Reader(_Observation, _SDMX_FORMAT, shape=shape)
    assert reader.rows(_message(_obs(value=b"15"))) == [_Observation("S1", dt.date(2026, 1, 1), 15.0, "A")]
    with pytest.raises(ReadError, match=r"is not a number: row 1$"):
        reader.frame(_message(_obs(value=b"1.5")))


@pytest.mark.parametrize(
    ("number", "refused"),
    [(re.compile(r"(?!0)[0-9.]+"), b"0.5"), (re.compile(r"\d+(?:\.\d+)?", re.ASCII), "\u0661.\u0665".encode())],
    ids=["a look-ahead", "ASCII digits alone"],
)
def test_an_observation_s_number_is_read_as_python_reads_it(number: re.Pattern[str], refused: bytes) -> None:
    shape = fr.Observations(statuses=("A",), absent=("",), number=number)
    reader = fr.Reader(_Observation, _SDMX_FORMAT, shape=shape)
    assert reader.rows(_message(_obs(value=b"1.5"))) == [_Observation("S1", dt.date(2026, 1, 1), 1.5, "A")]
    with pytest.raises(ReadError, match=r"is not a number: row 1$"):
        reader.frame(_message(_obs(value=refused)))


def test_an_observation_s_number_of_text_is_refused_when_built() -> None:
    with pytest.raises(LayoutError, match=r"^the Observations' number is '\[0-9\]\+', not a compiled pattern of str$"):
        fr.Observations(statuses=("A",), absent=("",), number=typing.cast("typing.Any", r"[0-9]+"))


def test_a_field_a_csv_reader_cannot_read_or_a_format_it_needs_is_refused_when_built() -> None:
    class Keyworded(msgspec.Struct, frozen=True, kw_only=True):
        a: str

    class Aliased(msgspec.Struct, frozen=True):
        a: Annotated[str, Label("a", alternatives=("b",))]

    class Mixed(msgspec.Struct, frozen=True):
        a: Literal[1, "b"]

    class Timed(msgspec.Struct, frozen=True):
        a: dt.datetime

    for row, words in [
        (Keyworded, "keyword-only"),
        (Aliased, "alternatives"),
        (Mixed, "the field 'a'"),
        (Timed, "needs the Format"),
    ]:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(row, fr.Csv())


class _Checked(msgspec.Struct, frozen=True):
    code: Annotated[str, msgspec.Meta(pattern=r"^[A-Z]+$")]
    side: Literal["buy", "sell"]
    size: float
    lots: int = 5


_CHECKED = fr.Reader(_Checked, fr.Csv())


@pytest.mark.parametrize(
    ("row", "words"),
    [
        ("ab,buy,1,", "a match for"),
        ("AB,hold,1,", "one of its values"),
        ("AB,buy,nan,", "NaN or an infinity"),
        ("AB,buy,,", "an empty cell"),
    ],
)
def test_a_cell_out_of_its_field_s_bounds_raises_naming_its_row(row: str, words: str) -> None:
    with pytest.raises(ReadError, match=f"{words}.*row 2"):
        _CHECKED.frame(f"code,side,size,lots\n{row}\n".encode())


def test_a_field_s_default_fills_its_empty_cell_and_as_written_keeps_its_text() -> None:
    assert _CHECKED.rows(b"code,side,size,lots\nAB,buy,1,\n") == [_Checked("AB", "buy", 1.0)]

    class Written(msgspec.Struct, frozen=True):
        symbol: Annotated[str, AsWritten()]
        close: float
        day: dt.date

    reader = fr.Reader(Written, fr.Csv())
    assert reader.rows(b"symbol,close,day\n ACME ,1,2026-11-16\n")[0].symbol == " ACME "


def test_a_reader_shows_itself_as_it_was_built_and_reads_two_ways_alone() -> None:
    reader = fr.Reader(_Price, fr.Csv(), null_values=["ND"], empty=True)
    assert repr(reader) == f"Reader(_Price, {fr.Csv()!r}, null_values=['ND'], empty=True)"
    assert repr(_PRICES) == f"Reader(_Price, {fr.Csv()!r})"
    assert [name for name in dir(reader) if not name.startswith("_")] == ["frame", "rows"]


def test_the_engine_refuses_a_frame_it_typed_otherwise_than_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = fr.Reader(_Price, fr.Csv())
    monkeypatch.setitem(reader._engine.dtypes, "close", pl.Int64)
    with pytest.raises(LayoutError, match="the engine typed"):
        reader.frame(b"symbol,close,day\nACME,1,2026-11-16\n")


def test_a_rust_panic_is_a_read_error_and_any_other_base_exception_passes() -> None:
    class PanicException(BaseException):
        """A stand-in for pyo3's, matched by its name."""

    @dataclasses.dataclass(frozen=True)
    class Raising:
        raised: BaseException

        def grid(self, stream: fx.Stream, read: fx.ReadContext) -> fx.Grid:
            del stream, read
            raise self.raised

    @dataclasses.dataclass(frozen=True)
    class RaisingParts(Raising):
        """A format read part by part whose parts' opening raises: a workbook's, read sheet by sheet."""

        every: typing.ClassVar[bool] = True
        stated: typing.ClassVar[frozenset[str]] = frozenset()

        def each(self, data: bytes) -> Iterator[tuple[re.Match[str], fx.Parser]]:
            del data
            raise self.raised

    for format in (Raising, RaisingParts):  # noqa: A001 (the stage)
        with pytest.raises(ReadError, match=r"^the body made the reader's Rust code panic") as raised:
            fr.Reader(_Price, format(PanicException("index out of bounds"))).frame(b"")
        assert type(raised.value.__cause__) is PanicException
        with pytest.raises(KeyboardInterrupt):
            fr.Reader(_Price, format(KeyboardInterrupt())).frame(b"")


def test_titled_states_its_titles_groups_and_a_long_sheet_s_keys_are_text() -> None:
    assert fr.Titled([re.compile(r"(?P<count>\d+) rows of (?P<day>.+)")]).stated == frozenset({"day"})
    reader = fr.Reader(_Reading, fr.Sheet(), shape=fr.Long(keys=re.compile(r"[A-Z][a-z]{2}"), empty_cells="drop"))
    assert reader.rows(workbook({"S": [[None, "Jan"], ["A", 1.5]]})) == [_Reading("A", "Jan", 1.5)]


@pytest.mark.parametrize(
    "text",
    [
        "a,b\n1,2\n",
        "a,b\r\n1,2\r\n3",
        "a,b\n\n1,2,3\n4\n",
        'a,b\n"x,y",z\n"q""r",\n',
        'a,b\nx"y,z\n',
        "a,b\n,\n ,  \n",
        "a\n1,2\n",
        'a,b\n"x\ny",z\n\n"p\r\nq"\n',
        'a\n"x\ny",z\n',
        'a,"b"\n"x"y,z\n',
        'a,b\n"x\n',
        "a,b\n1\x0c2\n",
        "a,b\n1\r2\n",
    ],
)
@pytest.mark.parametrize("fmt", [fr.Csv(), fr.Csv(separator="|", quote=None), fr.Csv(separator=";")])
def test_a_csv_s_grid_is_its_reading_by_csv(text: str, fmt: fr.Csv) -> None:
    """A CSV's rows are ``csv``'s, of its lines split at LF; where ``csv`` refuses it, so does the reader."""
    body = text.encode()
    by_csv = _by_csv(text, fmt.separator, fmt.quote, strict=True)
    if isinstance(by_csv[0], str):
        with pytest.raises(ReadError, match=re.escape(f"row {by_csv[1]}: {by_csv[0]}")):
            fmt.grid(io.BytesIO(body), fx.ReadContext(body))
        return
    grid = fmt.grid(io.BytesIO(body), fx.ReadContext(body))
    rows = [list(row[:width]) for row, width in zip(grid.cells.rows(), grid.widths, strict=True)]
    assert (rows, grid.widths.to_list(), grid.raw.to_list(), grid.numbers.to_list()) == by_csv


def test_a_csv_opening_with_a_space_reads_its_numbers_as_its_grid_does() -> None:
    class Spaced(msgspec.Struct, frozen=True):
        count: Annotated[int, Label(" count")]

    assert fr.Reader(Spaced, fr.Csv()).rows(b" count\n5\n") == [Spaced(5)]
    with pytest.raises(ReadError, match="' 5' is not a whole number: row 2"):
        fr.Reader(Spaced, fr.Csv()).rows(b" count\n 5\n")


def test_a_csv_s_dates_alone_booleans_and_as_written_text_under_a_cleaner() -> None:
    class Day(msgspec.Struct, frozen=True):
        day: dt.date

    assert fr.Reader(Day, fr.Csv()).rows(b"day\n2026-11-16\n") == [Day(dt.date(2026, 11, 16))]

    class Open(msgspec.Struct, frozen=True):
        name: Annotated[str, AsWritten()]
        open: bool

    reader = fr.Reader(Open, fr.Csv(), cells=[fr.Padded()])
    assert reader.rows(b"name,open\n a ,true\nb, false\n") == [Open(" a ", open=True), Open("b", open=False)]
    with pytest.raises(ReadError, match="'yes' is not a true or false: row 2"):
        fr.Reader(Open, fr.Csv()).frame(b"name,open\na,yes\n")


def test_a_sheet_reads_a_huge_number_and_a_text_written_like_a_moment() -> None:
    class Mark(msgspec.Struct, frozen=True):
        size: float
        note: str
        at: dt.date | None

    body = workbook(
        {"S": [["size", "note", "at"], [-1e300, "2026-01-02 03:04:05", dt.date(2026, 1, 2)], [2, "x", None]]}
    )
    assert fr.Reader(Mark, fr.Sheet()).rows(body) == [
        Mark(-1e300, "2026-01-02 03:04:05", dt.date(2026, 1, 2)),
        Mark(2.0, "x", None),
    ]


def test_a_column_of_few_distinct_cells_is_typed_a_cell_once_and_a_bad_one_named_by_its_row() -> None:
    class Dated(msgspec.Struct, frozen=True):
        day: Annotated[dt.date | None, Format("%Y-%m-%d")]
        v: int

    reader = fr.Reader(Dated, fr.Csv())
    days = ["2026-11-16", "", "2026-11-16", "2026-11-16", "2026-11-17", "2026-11-16"]
    body = ("day,v\n" + "".join(f"{day},{n}\n" for n, day in enumerate(days))).encode()
    expected = [dt.date.fromisoformat(day) if day else None for day in days]
    assert [row.day for row in reader.rows(body)] == expected
    with pytest.raises(ReadError, match="row 6"):
        reader.frame(body.replace(b"2026-11-17", b"2026-13-17"))


class _Mixed(msgspec.Struct, frozen=True):
    s: str | None
    i: int | None
    f: float | None
    b: bool | None
    d: Annotated[dt.date | None, Format("%Y-%m-%d")]


_MIXED_BODIES = [
    b"s,i,f,b,d\na,1,1.5,true,2026-11-16\n",
    b"s,i,f,b,d\r\n,,,,\r\n  ,+3,.5,false,\r\n",
    b's,i,f,b,d\n"x,y",-2,1e-400,,\n"q""r",7,nan,,\n',
    b's,i,f,b,d\n"a\nb",1,2,true,2026-11-16\n',
    b's,i,f,b,d\na"b,1,2,true,\n',
    b'"s\nt",i,f,b,d\na,1,2,true,\n',
    b"s,i,f,b,d\na,x,2,true,\n",
    b"s,i,f,b,d\na,1,2,true\n",
    b"s,i,f,b,d\na,1,2,true,,\n",
    b"s,i,f,b,d\n\na,1,2,true,\n",
    b"s,i,f,b,d\nNA,NA,NA,NA,NA\n",
    b"s,i,f\n",
    b"s,i,f,b,d\na,1,2,True,\n",
    b"s,i,f,b,d\na,1,2,true,2026-13-01\n",
]


@pytest.mark.parametrize("body", _MIXED_BODIES)
@pytest.mark.parametrize("null_values", [(), ("NA",)])
def test_a_csv_s_plain_columns_typed_natively_are_its_columns_typed_one_by_one(
    body: bytes, null_values: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The native typer's frame, or its error, is the engine's typing a column at a time, in polars, by its rules."""
    native = fr.Reader(_Mixed, fr.Csv(), null_values=null_values, empty=True)
    by_column = fr.Reader(_Mixed, fr.Csv(), null_values=null_values, empty=True)
    monkeypatch.setattr(by_column._engine, "_fused", lambda *_: {})
    try:
        expected = by_column.frame(body)
    except ReadError as e:
        with pytest.raises(type(e), match=re.escape(str(e))):
            native.frame(body)
        return
    assert native.frame(body).equals(expected)


class _Plain(msgspec.Struct, frozen=True):
    s: str | None
    i: int | None
    f: float | None
    b: bool | None


_HEADER: list[Cell] = ["s", "i", "f", "b"]


def _sheet_grid(body: bytes, sheet: str | int | None = "S") -> fx.Cells:
    """Return the grid of *body*'s sheet *sheet*, as a reader of it reads it first."""
    return fr.Sheet(sheet=sheet).grid(io.BytesIO(body), fx.ReadContext(body=body))


#: Each sheet's rows below the header, and whether its typed read takes its grid: the grid's reading reads each alike.
_PLAIN_SHEETS: list[tuple[list[list[Cell]], bool]] = [
    ([["a", 1, 1.5, True], ["b", -2, 3, False]], True),
    ([["  ", 1, 1.5, True]], True),  # a cell of spaces among others, which the engine blanks
    ([["NA", 1, 1.5, True]], True),  # a word for none, which the engine reads as one where it is
    ([["a", 1.5, 1.5, True]], False),  # a number not whole in an integer's column
    ([["a", 2.0**63, 1.5, True]], False),  # a whole number past an integer's
    ([["a", 1, "x", True]], False),  # a text cell among numbers: kinds mixed
    ([["a", 1, 1.5, "true"]], False),  # a boolean's column of text
    ([[1, 1, 1.5, True]], False),  # a text's column of numbers
    ([["a", 1, 1.5, True], ["b", None, 2.5, False]], True),  # an empty cell, which the engine reads as none
    ([["a", 1, 1.5, True], [None, None, None, None], ["b", 1, 1.5, True]], False),  # an empty row
    ([["a", 1, 1.5, True, "stray"]], False),  # a cell right of the header
    ([["a", 1, dt.date(2026, 11, 16), True]], False),  # a moment
    ([], True),  # a header and no rows
]


@pytest.mark.parametrize(("rows", "loaded"), _PLAIN_SHEETS)
@pytest.mark.parametrize("null_values", [(), ("NA",)])
def test_a_sheet_s_typed_read_is_its_grid_s_reading(
    rows: list[list[Cell]],
    loaded: bool,  # noqa: FBT001 (a parameter of the test's)
    null_values: tuple[str, ...],
) -> None:
    """A header and its rows read typed give the grid's frame, or its error, whichever reads them."""
    body = workbook({"S": [_HEADER, *rows]})
    direct = fr.Reader(_Plain, fr.Sheet(sheet="S"), null_values=null_values, empty=True)
    by_grid = fr.Reader(_Plain, fr.Sheet(sheet="S"), null_values=null_values, empty=True)
    by_grid._typed = None
    assert direct._typed is not None
    assert (fr.Sheet(sheet="S").typed(_sheet_grid(body), direct._typed, null_values) is not None) is loaded
    try:
        expected = by_grid.frame(body)
    except ReadError as e:
        with pytest.raises(type(e), match=re.escape(str(e))):
            direct.frame(body)
        return
    assert direct.frame(body).equals(expected)


def test_a_sheet_s_typed_read_the_engine_refuses_is_read_again_by_its_grid_to_name_the_row() -> None:
    class Count(msgspec.Struct, frozen=True):
        n: Annotated[int, msgspec.Meta(ge=0)]

    body = workbook({"S": [["n"], [1], [-1]]})
    reader = fr.Reader(Count, fr.Sheet(sheet="S"))
    assert reader._typed is not None
    assert fr.Sheet(sheet="S").typed(_sheet_grid(body), reader._typed, []) is not None
    with pytest.raises(ReadError, match="cell -1 is not at least 0: row 3"):
        reader.frame(body)


def test_a_sheet_s_typed_read_of_text_alone_leaves_a_row_of_spaces_to_the_grid() -> None:
    """A row whose every cell is text of spaces is one the grid finds empty, and refuses: the typed read leaves it."""

    class Text(msgspec.Struct, frozen=True):
        s: str | None
        t: str | None

    body = workbook({"S": [["s", "t"], ["a", "b"], [" ", ""]]})
    reader = fr.Reader(Text, fr.Sheet(sheet="S"))
    assert reader._typed is not None
    assert fr.Sheet(sheet="S").typed(_sheet_grid(body), reader._typed, []) is None
    with pytest.raises(ReadError, match="row 3 is empty"):
        reader.frame(body)
    assert (
        fr.Sheet(sheet="S").typed(_sheet_grid(workbook({"S": [["s", "t"], ["a", " "]]})), reader._typed, []) is not None
    )


def test_a_sheet_reads_by_its_grid_where_a_field_is_not_plain() -> None:
    """A flag's field, or an as-written one, is the grid's to read: its column's kind does not say what each cell holds.

    A date's is read typed, its moment cells or its text by its Format.
    """

    class Flagged(msgspec.Struct, frozen=True):
        s: str
        f: Annotated[bool, Flag(true="Y", false="N")]

    assert fr.Reader(Flagged, fr.Sheet())._typed is None

    class Dated(msgspec.Struct, frozen=True):
        s: str
        d: Annotated[dt.datetime, Format("%Y-%m-%d %H:%M", time_zone="UTC")]

    assert fr.Reader(Dated, fr.Sheet())._typed == {"s": pl.String, "d": pl.Datetime("us", "UTC")}

    class Written(msgspec.Struct, frozen=True):
        s: Annotated[str, AsWritten()]

    assert fr.Reader(Written, fr.Sheet())._typed is None


def test_an_xls_sheet_is_read_by_its_grid_where_its_typed_read_finds_another_header() -> None:
    """An Excel 97 workbook, bounded as it opens: its typed read finds another header, and its grid names the row."""

    class Note(msgspec.Struct, frozen=True):
        note: str

    body = (Path(__file__).parent / "fixtures" / "eia_ngsstats.xls").read_bytes()
    reader = fr.Reader(Note, fr.Sheet(sheet="ngsstats 2026 (2021-2025)"))
    assert reader._typed is not None
    assert (
        fr.Sheet(sheet="ngsstats 2026 (2021-2025)").typed(
            _sheet_grid(body, "ngsstats 2026 (2021-2025)"), reader._typed, []
        )
        is None
    )
    with pytest.raises(RaggedRowError, match="row 2 holds a cell right of the header's last"):
        reader.frame(body)


class TestWhereAReadWentWrong:
    """A read's ``ReadError`` carries the row, the label and the member, as values beside its message."""

    def test_a_cell_names_its_row_and_label(self) -> None:
        with pytest.raises(ReadError) as caught:
            fr.Reader(_WhereDay, fr.Csv()).rows(b"Day\n01/02/2026\n1/2/2026\n")
        assert (caught.value.row, caught.value.label, caught.value.member) == (3, "Day", None)

    def test_an_empty_cell_names_its_row_and_label(self) -> None:
        with pytest.raises(ReadError) as caught:
            fr.Reader(_WhereDay, fr.Csv()).rows(b'Day\n01/02/2026\n""\n')
        assert (caught.value.row, caught.value.label) == (3, "Day")

    def test_a_ragged_row_names_its_row(self) -> None:
        with pytest.raises(RaggedRowError) as caught:
            fr.Reader(_WhereDay, fr.Csv()).rows(b"Day\n01/02/2026,x\n")
        assert (caught.value.row, caught.value.label) == (2, None)

    def test_a_zip_members_cell_names_the_member(self) -> None:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(_member("days.csv"), b"Day\n1/2/2026\n")
        with pytest.raises(ReadError) as caught:
            fr.Reader(_WhereDay, fr.Csv(), source=fr.Zip(re.compile(r".*\.csv"))).rows(out.getvalue())
        assert (caught.value.row, caught.value.label, caught.value.member) == (2, "Day", "days.csv")

    class Count(msgspec.Struct, frozen=True, gc=False):
        n: Annotated[int, Label("N")]

    class Dotted(msgspec.Struct, frozen=True, gc=False):
        n: Annotated[int, Label(".n")]

    class Child(msgspec.Struct, frozen=True, gc=False):
        n: Annotated[int, Label("n")]

    _TWO_RUNS = b"<table><tr><th>N</th></tr><tr><td>1</td></tr><tr><td>1<sup>2</sup></td></tr></table>"

    @pytest.mark.parametrize(
        ("read", "body", "error", "row", "label"),
        [
            (
                fr.Reader(Count, fr.Csv()).rows,
                b'N\n"1\n2"\n"3"4\n',
                ReadError("row 4: ',' expected after '\"'"),
                4,
                None,
            ),
            (
                fr.Reader(Count, fr.Csv()).rows,
                b'N\n"1\n2"\n"3\n',
                TruncatedFileError("row 4: unexpected end of data"),
                4,
                None,
            ),
            (
                fr.Reader(Count, fr.Html()).rows,
                _TWO_RUNS,
                ReadError("row 2: its 'N' cell holds the text runs ['1', '2'], not one"),
                2,
                "N",
            ),
            (
                fr.Reader(Count, fr.Html(unread_cells="value"), table=fr.Header(header=fr.Headers(unread=["X"]))).rows,
                b"<table><tr><th>N</th><th>X</th></tr><tr><td>1</td><td>1<b>2</b></td></tr></table>",
                ReadError("row 1: its 'X' cell holds the text runs ['1', '2'], not one"),
                1,
                "X",
            ),
            (
                fr.Reader(Count, fr.Html()).rows,
                b"<table><tr><th>N</th></tr><tr><td>1</td><td>2</td></tr></table>",
                RaggedRowError("row 1 of the table under header ['N'] has 2 cells: ['1', '2']"),
                1,
                None,
            ),
            (
                fr.Reader(Dotted, fr.HtmlRecords(record="div")).rows,
                b"<div><i class='n'>1</i></div><div><i class='n'>1</i><i class='n'>2</i></div>",
                ReadError("record 2 holds 2 elements '.n' finds, not one"),
                2,
                ".n",
            ),
            (
                fr.Reader(Dotted, fr.HtmlRecords(record="div")).rows,
                b"<div><i class='n'>1<b>2</b></i></div>",
                ReadError("record 1: its '.n' cell holds the text runs ['1', '2'], not one"),
                1,
                ".n",
            ),
            (
                fr.Reader(Count, fr.HtmlRecords(record="div", heading="h2", heading_pattern=re.compile(r"\d{4}"))).rows,
                b"<div><i>1</i></div>",
                ReadError("record 1 sits under no heading matching '\\\\d{4}'"),
                1,
                None,
            ),
            (
                fr.Reader(Count, fr.Xml(root="t", record="r")).rows,
                b"<t><r><N>1</N></r><r><M>2</M></r></t>",
                UnknownLayoutError("record 2 is <r> of ['M'], not <r> of leaf elements ['N']"),
                2,
                None,
            ),
            (
                fr.Reader(Count, fr.Xml(root="t", record="r")).rows,
                b"<t><r><N>1</N>junk</r></t>",
                UnknownLayoutError("record 1 holds the text 'junk' beside its leaf elements"),
                1,
                None,
            ),
            (
                fr.Reader(Child, fr.XmlRecords(root="t", record="r")).rows,
                b"<t><r><n>1</n><n>2</n></r></t>",
                ReadError("record 1's 'n' finds 2 nodes, not one"),
                1,
                "n",
            ),
        ],
        ids=[
            "csv misquoted",
            "csv cut",
            "html runs",
            "html unread runs",
            "html ragged",
            "records elements",
            "records runs",
            "records heading",
            "xml record",
            "xml text",
            "xml nodes",
        ],
    )
    def test_a_row_its_message_names_is_on_the_error(
        self, read: typing.Callable[[bytes], object], body: bytes, error: ReadError, row: int, label: str | None
    ) -> None:
        with pytest.raises(ReadError) as caught:
            read(body)
        assert (type(caught.value), str(caught.value), caught.value.row, caught.value.label) == (
            type(error),
            str(error),
            row,
            label,
        )

    def test_the_values_survive_pickling(self) -> None:
        error = ReadError("x", row=2, label="Day", member="m")
        copied = pickle.loads(pickle.dumps(error))  # noqa: S301 (an error of its own)
        assert (str(copied), copied.row, copied.label, copied.member) == ("x", 2, "Day", "m")


class _WhereDay(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Label("Day"), Format("%m/%d/%Y")]


class TestFoundByProperties:
    """Defects tests/test_properties.py found, each kept as a case of its own."""

    def test_a_csv_cell_holding_a_vertical_tab_or_a_line_separator_is_one_cell(self) -> None:
        # str.splitlines breaks at both, which a CSV row runs on past; until 2026-11-18 the row read as ragged.
        reader = fr.Reader(_WhereName, fr.Csv())
        assert reader.rows("Name\na\x0bb\nc\u2028d\n".encode()) == [_WhereName("a\x0bb"), _WhereName("c\u2028d")]

    def test_a_csv_cell_holding_a_lone_cr_keeps_it(self) -> None:
        reader = fr.Reader(_WhereName, fr.Csv())
        assert reader.rows(b'Name\na\rb\n"c\rd"\n') == [_WhereName("a\rb"), _WhereName("c\rd")]
        with pytest.raises(ReadError) as caught:
            fr.Reader(_WhereDay, fr.Csv()).rows(b"Day\n1/2\r/2026\n")
        assert caught.value.row == 2

    def test_a_sheets_number_cell_at_2_to_the_53_is_no_int(self) -> None:
        class Count(msgspec.Struct, frozen=True, gc=False):
            count: Annotated[int, Label("Count")]

        reader = fr.Reader(Count, fr.Sheet(sheet="S"))
        assert reader.rows(workbook({"S": [["Count"], [2**53 - 1]]})) == [Count(2**53 - 1)]
        with pytest.raises(
            ReadError, match=r"not a whole number a number cell holds exactly \(below 2\*\*53\): row 2$"
        ):
            reader.rows(workbook({"S": [["Count"], [2**53 + 1]]}))


class _WhereName(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]


class TestThousandsZippedOrBareAndTranscoded:
    """Three stages: Thousands, a zip of a member or the body bare, and Transcoded."""

    class Volume(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        shares: Annotated[int | None, Label("Shares")]
        price: Annotated[float, Label("Price")]

    def test_thousands_reads_each_grouped_number_and_leaves_text(self) -> None:
        reader = fr.Reader(self.Volume, fr.Csv(separator="|"), cells=[fr.Thousands()])
        assert reader.rows(b"Name|Shares|Price\nA, Inc.|1,782,319|-1,234.5\nB||7\n") == [
            self.Volume("A, Inc.", 1782319, -1234.5),
            self.Volume("B", None, 7.0),
        ]

    @pytest.mark.parametrize(("cell", "what"), [("12,34", "whole number"), ("1,0000", "whole number")])
    def test_thousands_refuses_a_comma_out_of_place_naming_its_row(self, cell: str, what: str) -> None:
        reader = fr.Reader(self.Volume, fr.Csv(separator="|"), cells=[fr.Thousands()])
        with pytest.raises(ReadError, match=rf"^the 'Shares' cell '{cell}' is not a {what}: row 3$") as caught:
            reader.rows(f"Name|Shares|Price\nA|1|1\nB|{cell}|1\n".encode())
        assert (caught.value.row, caught.value.label) == (3, "Shares")

    def test_thousands_reads_numbers_written_with_separators(self) -> None:
        body = b"Name|Shares|Price\nA|1,000|2,000.25\nB|-12|3\n"
        assert fr.Reader(self.Volume, fr.Csv(separator="|"), cells=[fr.Thousands()]).rows(body) == [
            self.Volume("A", 1000, 2000.25),
            self.Volume("B", -12, 3.0),
        ]

    @staticmethod
    def _zip(name: str, data: bytes) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(_member(name), data)
        return out.getvalue()

    def test_a_bare_zip_source_reads_the_member_or_the_body(self) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(re.compile(r".*\.csv"), bare=True))
        assert reader.rows(b"Name\na\n") == [_WhereName("a")]
        assert reader.rows(self._zip("x.csv", b"Name\nb\n")) == [_WhereName("b")]
        with pytest.raises(ReadError):  # a zip of no such member is read whole: no CSV
            reader.rows(self._zip("x.txt", b"Name\nc\n"))

    def test_a_bare_zip_source_refuses_a_zip_that_will_not_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unopenable(*_: object) -> typing.NoReturn:
            msg = "a header zipfile cannot read"
            raise OSError(msg)

        monkeypatch.setattr(zipfile, "ZipFile", unopenable)
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(re.compile(r".*\.csv"), bare=True))
        with pytest.raises(
            CorruptArchiveError, match=r"^the body is a zip that will not open: a header zipfile cannot"
        ):
            reader.rows(b"PK\x03\x04")

    def test_a_bare_zip_source_refuses_a_zip_cut_short(self) -> None:
        """A download stopped halfway opens with a zip's first record: it is a zip to fetch again, not the file."""
        whole = _zipped({"data.csv": b"Name\n" + b"".join(b"x%d\n" % at for at in range(2000))})
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(re.compile(r"data\.csv"), bare=True))
        assert len(reader.rows(whole)) == 2000
        with pytest.raises(CorruptArchiveError) as caught:
            reader.rows(whole[: len(whole) // 2])
        assert (type(caught.value), str(caught.value)) == (
            CorruptArchiveError,
            "the body is a zip that will not open: File is not a zip file",
        )

    def test_transcoded_reads_a_legacy_encoding_and_drops_its_eof_byte(self) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Transcoded(["utf-8", "cp1252"], eof=b"\x1a"))
        assert reader.rows("Name\ncafé\n".encode("cp1252") + b"\x1a") == [_WhereName("café")]
        assert reader.rows("Name\ncafé\n".encode()) == [_WhereName("café")]

    @pytest.mark.parametrize("spelling", ["utf-16", "UTF-16", "utf_16", "U16"])
    def test_transcoded_reads_utf_16_only_where_the_body_opens_with_its_mark_however_it_is_spelled(
        self, spelling: str
    ) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Transcoded([spelling, "cp1252"]))
        assert reader.rows("Name\ncafé\n".encode("cp1252")) == [_WhereName("café")]  # bytes UTF-16 decodes, no mark
        assert reader.rows("Name\ncafé\n".encode("utf-16")) == [_WhereName("café")]

    def test_transcoded_reads_a_zips_member(self) -> None:
        source = fr.Transcoded(["cp1252"], source=fr.Zip(re.compile(r".*\.csv")))
        body = self._zip("x.csv", "Name\n€\n".encode("cp1252"))
        assert fr.Reader(_WhereName, fr.Csv(), source=source).rows(body) == [_WhereName("€")]

    def test_transcoded_refuses_what_no_encoding_reads_unless_lossy(self) -> None:
        with pytest.raises(EncodingError, match=r"^the body is not utf-8: "):
            fr.Reader(_WhereName, fr.Csv(), source=fr.Transcoded(["utf-8"])).rows(b"Name\n\xff\n")
        lossy = fr.Reader(_WhereName, fr.Csv(), source=fr.Transcoded(["utf-8"], lossy=True))
        assert lossy.rows(b"Name\n\xff\n") == [_WhereName("�")]

    @pytest.mark.parametrize("encodings", [[], "utf-8", ["no-such-codec"]])
    def test_transcoded_refuses_no_codecs_when_built(self, encodings: list[str] | str) -> None:
        with pytest.raises(LayoutError):
            fr.Transcoded(encodings)


class TestPreamble:
    """One table finder for a CSV's preamble and a sheet's (PreambleCsv, PreambleSheet): its header found."""

    class Count(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        n: Annotated[int, Label("N")]

    def test_a_csv_preamble_is_dropped(self) -> None:
        body = b'Daily report\nSource: X\n\n"Name",N\na,1\nb,2\n'
        rows = fr.Reader(self.Count, fr.Csv(), table=fr.Preamble()).rows(body)
        assert rows == [self.Count("a", 1), self.Count("b", 2)]

    def test_a_sheet_preamble_is_dropped(self) -> None:
        body = workbook({"S": [["Banner"], [None], ["Name", "N"], ["a", 1]]})
        rows = fr.Reader(self.Count, fr.Sheet(sheet="S"), table=fr.Preamble()).rows(body)
        assert rows == [self.Count("a", 1)]

    def test_an_error_names_the_files_own_row(self) -> None:
        with pytest.raises(ReadError, match=r"^the 'N' cell 'x' is not a whole number: row 3$"):
            fr.Reader(self.Count, fr.Csv(), table=fr.Preamble()).rows(b"Title\nName,N\na,x\n")

    def test_a_label_of_its_own_finds_the_header(self) -> None:
        reader = fr.Reader(self.Count, fr.Csv(), table=fr.Preamble(label="Name"))
        assert reader.rows(b"Name of the file\nName,N\na,1\n") == [self.Count("a", 1)]

    @pytest.mark.parametrize("body", [b"Title\nNope,N\na,1\n", b"\nTitle\n"], ids=["no such row", "no header at all"])
    def test_a_grid_with_no_header_raises(self, body: bytes) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^no row opens with the header's first label 'Name'$"):
            fr.Reader(self.Count, fr.Csv(), table=fr.Preamble()).rows(body)

    def test_a_preamble_opening_with_blank_lines_is_dropped(self) -> None:
        reader = fr.Reader(self.Count, fr.Csv(), table=fr.Preamble())
        assert reader.rows(b"\n\nTitle\n\nName,N\na,1\n") == [self.Count("a", 1)]

    def test_a_blank_line_where_the_header_stands_is_refused_by_its_row(self) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^the body opens with a blank line, not its header$"):
            fr.Reader(self.Count, fr.Csv()).rows(b"\nName,N\na,1\n")
        reader = fr.Reader(self.Count, fr.Csv(), table=fr.Titled([re.compile("Report")]))
        with pytest.raises(UnknownLayoutError, match=r"^row 2 is blank, not the header$") as caught:
            reader.rows(b"Report\n\nName,N\na,1\n")
        assert caught.value.row == 2


class TestHeaderRules:
    """A finder's header rule: a file under several headers (HeadersCsv), or one named in any order (NamedCsv)."""

    class Holding(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        n: Annotated[int, Label("N")]
        shares: Annotated[int | None, Label("Shares")] = None

    @staticmethod
    def _published() -> fr.Reader[TestHeaderRules.Holding]:
        rule = fr.Headers(lacking=((), ("shares",)), blank=("Filler",), unread=("notes",))
        return fr.Reader(TestHeaderRules.Holding, fr.Csv(), table=fr.Header(header=rule))

    @staticmethod
    def _named(required: Sequence[str] = ()) -> fr.Reader[TestHeaderRules.Holding]:
        return fr.Reader(TestHeaderRules.Holding, fr.Csv(), table=fr.Header(header=fr.Named(required=required)))

    @pytest.mark.parametrize(
        ("body", "rows"),
        [
            (b"Name,N,Shares\na,1,2\n", [Holding("a", 1, 2)]),
            (b"Name,N\na,1\n", [Holding("a", 1)]),
            (b"Name,Filler,N,Filler\na,,1,\n", [Holding("a", 1)]),
            (b"notes,Name,N\nhi,a,1\n", [Holding("a", 1)]),
        ],
        ids=["whole", "lacking", "blank columns", "an unread column"],
    )
    def test_a_published_header_reads_under_each_header_the_rule_allows(
        self, body: bytes, rows: list[TestHeaderRules.Holding]
    ) -> None:
        assert self._published().rows(body) == rows

    @pytest.mark.parametrize("body", [b"N,Name\n1,a\n", b"Name\na\n", b"Name,N,Shares,X\na,1,2,3\n"])
    def test_a_header_none_of_the_files_is_refused(self, body: bytes) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^the header \[.*\] is none of the file's \[\['Name', 'N', 'S"):
            self._published().rows(body)

    @pytest.mark.parametrize("held", ["x", " "])
    def test_a_blank_column_holding_anything_is_refused_by_its_row(self, held: str) -> None:
        # A space too: a blank column holds nothing.
        with pytest.raises(
            ReadError, match=rf"^the 'Filler' column holds '{held}', and it never holds a value: row 3$"
        ) as e:
            self._published().rows(f"Name,Filler,N\na,,1\nb,{held},2\n".encode())
        assert (e.value.row, e.value.label) == (3, "Filler")

    def test_a_header_the_file_is_not_published_under_is_refused_though_it_is_the_whole(self) -> None:
        reader = fr.Reader(self.Holding, fr.Csv(), table=fr.Header(header=fr.Headers(lacking=[("shares",)])))
        assert reader.rows(b"Name,N\na,1\n") == [self.Holding("a", 1)]
        with pytest.raises(UnknownLayoutError, match="is none of the file's"):
            reader.rows(b"Name,N,Shares\na,1,2\n")

    @pytest.mark.parametrize(
        ("body", "rows"),
        [
            (b"N,Name\n1,a\n", [Holding("a", 1)]),
            (b"Shares,notes,N,Name\n3,hi,1,a\n", [Holding("a", 1, 3)]),
            (b"Name,N,Filler\na,1,\n", [Holding("a", 1)]),
        ],
    )
    def test_a_named_header_reads_its_labels_in_any_order(
        self, body: bytes, rows: list[TestHeaderRules.Holding]
    ) -> None:
        reader = fr.Reader(self.Holding, fr.Csv(), table=fr.Header(header=fr.Named(blank=["Filler"], unread=["notes"])))
        assert reader.rows(body) == rows

    @pytest.mark.parametrize(
        ("body", "words"),
        [
            (b"Name\na\n", r"lacks \['N'\], which every one names"),
            (b"Name,N,Bogus,Nope\na,1,2,3\n", r"names \['Bogus', 'Nope'\], which are no field's labels"),
            (b"Name,N,N\na,1,2\n", r"names \['N'\] twice"),
        ],
        ids=["a required column lacked", "a cell no label names", "a label twice"],
    )
    def test_a_named_header_is_refused_for(self, body: bytes, words: str) -> None:
        with pytest.raises(UnknownLayoutError, match=words):
            self._named().rows(body)

    def test_a_required_field_that_may_be_empty_is_in_every_header(self) -> None:
        reader = self._named(required=["shares"])
        assert reader.rows(b"Shares,N,Name\n,1,a\n") == [self.Holding("a", 1)]
        with pytest.raises(UnknownLayoutError, match=r"lacks \['Shares'\]"):
            reader.rows(b"N,Name\n1,a\n")

    def test_a_header_writes_a_label_as_its_alternative_or_folded(self) -> None:
        class Filed(msgspec.Struct, frozen=True, gc=False):
            number: Annotated[str, Label("file_number", alternatives=("file_no",))]
            form: Annotated[str, Label("form")]

        reader = fr.Reader(Filed, fr.Csv(), table=fr.Header(header=fr.Named(heading=str.lower)))
        assert reader.rows(b"FORM,File_No\n10-K,001\n") == [Filed("001", "10-K")]
        assert reader.rows(b"file_number,form\n002,8-K\n") == [Filed("002", "8-K")]

    def test_a_sheet_reads_under_either_rule(self) -> None:
        named = fr.Reader(self.Holding, fr.Sheet(sheet="S"), table=fr.Header(header=fr.Named()))
        assert named.rows(workbook({"S": [["Shares", "N", "Name"], [3, 1, "a"]]})) == [self.Holding("a", 1, 3)]
        published = fr.Reader(
            self.Holding, fr.Sheet(sheet="S"), table=fr.Header(header=fr.Headers(lacking=[(), ("shares",)]))
        )
        assert published.rows(workbook({"S": [["Name", "N"], ["a", 1]]})) == [self.Holding("a", 1)]

    def test_every_finder_takes_a_rule(self) -> None:
        rule = fr.Named()
        trailer = fr.Trailer(re.compile(r"(?P<count>\d+) rows"), table=fr.Header(header=rule))
        titled = fr.Titled([re.compile("Report")], header=rule)
        for table, body in [
            (fr.Preamble(label="N", header=rule), b"Title\nN,Name\n1,a\n"),
            (trailer, b"N,Name\n1,a\n1 rows\n"),
            (titled, b"Report\nN,Name\n1,a\n"),
        ]:
            assert fr.Reader(self.Holding, fr.Csv(), table=table).rows(body) == [self.Holding("a", 1)]

    def test_a_stated_field_is_in_no_header(self) -> None:
        class Stamped(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            on: str

        table = fr.Trailer(re.compile(r"as of (?P<on>\S+)"), table=fr.Header(header=fr.Headers()))
        assert fr.Reader(Stamped, fr.Csv(), table=table).rows(b"Name\na\nas of 2026\n") == [Stamped("a", "2026")]
        named = fr.Trailer(re.compile(r"as of (?P<on>\S+)"), table=fr.Header(header=fr.Named()))
        with pytest.raises(UnknownLayoutError, match=r"names \['on'\]"):
            fr.Reader(Stamped, fr.Csv(), table=named).rows(b"Name,on\na,x\nas of 2026\n")

    @pytest.mark.parametrize(
        ("rule", "words"),
        [
            (fr.Headers(lacking=()), "lacking is empty"),
            (fr.Headers(lacking=[("nope",)]), r"lack \['nope'\], which are no fields"),
            (fr.Headers(lacking=[("n",)]), r"lacking \['n'\] could never be read"),
            (fr.Named(required=["nope"]), r"required fields \['nope'\] are no fields"),
        ],
    )
    def test_a_rule_that_could_never_read_its_struct_is_refused_when_built(
        self, rule: fx.HeaderRule, words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(self.Holding, fr.Csv(), table=fr.Header(header=rule))

    def test_a_word_two_fields_share_and_an_alternative_no_named_header_reads_are_refused_when_built(self) -> None:
        class Shared(msgspec.Struct, frozen=True):
            a: Annotated[str, Label("a", alternatives=("b",))]
            b: str

        with pytest.raises(LayoutError, match="two fields share a label"):
            fr.Reader(Shared, fr.Csv(), table=fr.Header(header=fr.Named()))
        with pytest.raises(LayoutError, match="only a header read by name takes"):
            fr.Reader(Shared, fr.Csv(), table=fr.Header(header=fr.Headers()))

    def test_a_rule_and_a_shape_are_refused_together(self) -> None:
        with pytest.raises(LayoutError, match="a reader takes one"):
            fr.Reader(
                self.Holding, fr.Csv(), table=fr.Header(header=fr.Named()), shape=fr.Long(keys=re.compile(r"\d+"))
            )


class TestCut:
    """One finder for an irregular grid, a CSV's or a sheet's (CsvText, SheetText and GridFile's pieces): cut."""

    class Count(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        n: Annotated[int | None, Label("N")]

    @staticmethod
    def _pieces() -> dict[str, fr.Cut]:
        return {
            "header": fr.Cut(),
            "header_row": fr.Cut(header_row=3),
            "blank ended": fr.Cut(ends="blank"),
            "titled": fr.Cut(title="Table 2"),
            "filled": fr.Cut(filled=(2, 3)),
            "beside": fr.Cut(band=(1, 3)),
        }

    @pytest.mark.parametrize(
        ("piece", "body", "rows"),
        [
            ("header", b"Name,N\na,1\n,\nb,\n", [Count("a", 1), Count("b", None)]),
            ("header", b"Name,N\na,1,\n", [Count("a", 1)]),
            ("header", b"Name,N,\na,1\n", [Count("a", 1)]),
            ("header", b"Name,N\na\n", [Count("a", None)]),
            ("header_row", b"Title\n\nName,N\na,1\n", [Count("a", 1)]),
            ("blank ended", b"Name,N\na,1\n\nNotes,here\n", [Count("a", 1)]),
            ("blank ended", b"Name,N\na,1\n,,\nx,2\n", [Count("a", 1)]),
            ("titled", b"Table 1\nX,Y\n1,2\n\nTable 2\n\nName,N\na,1\n", [Count("a", 1)]),
            ("filled", b"Title\nName,N\na,1\n", [Count("a", 1)]),
            ("beside", b"x,Name,N,y\n,a,1,z\n", [Count("a", 1)]),
        ],
    )
    def test_a_csv_grid_is_cut_by_each_piece(self, piece: str, body: bytes, rows: list[TestCut.Count]) -> None:
        assert fr.Reader(self.Count, fr.Csv(), table=self._pieces()[piece]).rows(body) == rows

    def test_a_csv_grid_is_exact_and_padded_trims_its_cells(self) -> None:
        body = b"Name,N\n  ,  \na, 2\n"
        cut = self._pieces()["header"]
        with pytest.raises(ReadError, match="' 2' is not a whole number: row 3"):
            fr.Reader(self.Count, fr.Csv(), table=cut).rows(body)
        assert fr.Reader(self.Count, fr.Csv(), table=cut, cells=[fr.Padded()]).rows(body) == [self.Count("a", 2)]

    def test_a_sheet_grid_is_cut_its_cells_kinds_kept(self) -> None:
        for rows, expected in [
            ([["T"], ["Name", "N"], ["a", 1], [None, None], ["b", 2.0]], [self.Count("a", 1), self.Count("b", 2)]),
            ([[None, "T"], [None, "Name", "N"], [None, "a", 3]], [self.Count("a", 3)]),
        ]:
            body = workbook({"S": rows})
            reader = fr.Reader(self.Count, fr.Sheet(sheet="S"), table=fr.Cut(header_row=2))
            assert reader.rows(body) == expected

    def test_a_null_word_is_an_empty_cell_and_a_row_of_them_no_row(self) -> None:
        reader = fr.Reader(self.Count, fr.Csv(), table=fr.Cut(), null_values=["NA"])
        assert reader.rows(b"Name,N\na,NA\nNA,NA\nb,2\n") == [self.Count("a", None), self.Count("b", 2)]

    @pytest.mark.parametrize(
        ("cut", "body", "error", "words"),
        [
            (fr.Cut(), b"Name,N\na,1\nb,2,x\n", ReadError, r"^row 3 holds a cell past the header \['Name', 'N'\],"),
            (
                fr.Cut(header_row=3),
                b"Title\nName,N\n",
                UnknownLayoutError,
                r"^the body has 2 rows, and its header is row 3$",
            ),
            (
                fr.Cut(title="Table 2"),
                b"Table 2,x\nName,N\n",
                UnknownLayoutError,
                r"^no row is the title 'Table 2' alone$",
            ),
            (
                fr.Cut(title="Table 2"),
                b"Table 2\n\n",
                UnknownLayoutError,
                r"^the title 'Table 2' has no table below it$",
            ),
            (
                fr.Cut(filled=(2, 3)),
                b"No trades\n",
                EmptyBodyError,
                r"^the grid holds no table: no row of it fills 2 cells",
            ),
            (fr.Cut(), b",,Name\na,b,c\n", UnknownLayoutError, r"leaves two cells empty"),
            (fr.Cut(), b",,\na,b,c\n", ReadError, r"^row 2 holds a cell past the header \[\],"),
            (
                fr.Cut(full_rows=True),
                b"Name,N\na,1\n\nb\n",
                RaggedRowError,
                r"^row 4 has 1 field, not the widest row's 2$",
            ),
        ],
        ids=[
            "past the header",
            "no header row",
            "no title alone",
            "nothing under the title",
            "no table",
            "two empty",
            "an empty header",
            "short",
        ],
    )
    def test_a_grid_cut_raises(self, cut: fr.Cut, body: bytes, error: type[ReadError], words: str) -> None:
        with pytest.raises(error, match=words):
            fr.Reader(self.Count, fr.Csv(), table=cut).rows(body)

    def test_full_rows_reads_a_grid_whose_rows_are_full_and_blank_lines(self) -> None:
        reader = fr.Reader(self.Count, fr.Csv(), table=fr.Cut(full_rows=True))
        assert reader.rows(b"Name,N\na,1\n\nb,2\n") == [self.Count("a", 1), self.Count("b", 2)]

    def test_a_header_row_of_no_labels_over_no_cells_is_no_header_of_the_struct(self) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^the header \[\] is not \['Name', 'N'\]$"):
            fr.Reader(self.Count, fr.Csv(), table=fr.Cut()).rows(b",,\n,,\n")

    def test_a_grid_of_no_table_is_no_rows_where_the_reader_takes_one(self) -> None:
        assert fr.Reader(self.Count, fr.Csv(), table=fr.Cut(filled=(2, 3)), empty=True).rows(b"No trades\n") == []

    def test_a_title_in_a_grid_of_no_columns_is_not_found(self) -> None:
        with pytest.raises(UnknownLayoutError, match="no row is the title"):
            fr.Reader(self.Count, fr.Sheet(sheet="S"), table=fr.Cut(title="T")).rows(workbook({"S": []}))

    def test_a_title_alone_in_a_grid_of_one_column_is_found(self) -> None:
        class Name(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]

        assert fr.Reader(Name, fr.Csv(), table=fr.Cut(title="T")).rows(b"T\nName\na\n") == [Name("a")]

    def test_a_header_over_rows_reads_long(self) -> None:
        class Rate(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            key: str
            value: float | None

        keys = re.compile(r"Rates\x1f\d{4}")
        body = b",Rates,\nName,2024,2025\na,1,2\nb,,3\n"
        reader = fr.Reader(Rate, fr.Csv(), table=fr.Cut(header_row=2, above=1), shape=fr.Long(keys=keys))
        assert reader.rows(body) == [
            Rate("a", "Rates\x1f2024", 1.0),
            Rate("a", "Rates\x1f2025", 2.0),
            Rate("b", "Rates\x1f2024", None),
            Rate("b", "Rates\x1f2025", 3.0),
        ]
        with pytest.raises(UnknownLayoutError, match="heads two columns alike"):
            reader.rows(b",Rates,\nName,2024,2024\na,1,2\n")

    def test_a_heading_over_a_record_column_is_no_group_of_the_keys_right_of_it(self) -> None:
        # As 7.x's GroupedSheet read one: a heading over the record (a link, a title) heads no key, though it stacks
        # over the columns right of it with no heading of their own; a key's own heading, or the next, does.
        class Answer(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            question: str
            answer: str
            share: float

        reader = fr.Reader(
            Answer,
            fr.Csv(),
            table=fr.Cut(header_row=2, above=1),
            shape=fr.Long(keys=re.compile(r"(?P<question>[^\x1f]+)\x1f(?P<answer>[^\x1f]+)"), key_count=2),
        )
        assert reader.rows(b"a link,One,Two\nName,a,a\nx,1,2\n") == [
            Answer("x", "One", "a", 1.0),
            Answer("x", "Two", "a", 2.0),
        ]
        for body in (b"a link,,Two\nName,a,a\nx,1,2\n", b",,Two\nName,a,a\nx,1,2\n"):  # the record's heading, or none
            with pytest.raises(UnknownLayoutError, match=r"^the header's columns \['a'\] are not keys, which match "):
                reader.rows(body)

        class Rate(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            key: str
            value: float

        # A key of one pattern is its whole header as stacked, the record's heading over it too: no group is read.
        long = fr.Long(keys=re.compile(r"Rates\x1f\d{4}"))
        rates = fr.Reader(Rate, fr.Csv(), table=fr.Cut(header_row=2, above=1), shape=long)
        assert rates.rows(b"Rates,,\nName,2024,2025\na,1,2\n") == [
            Rate("a", "Rates\x1f2024", 1.0),
            Rate("a", "Rates\x1f2025", 2.0),
        ]

    def test_a_header_rule_reads_a_cut_header(self) -> None:
        cut = fr.Cut(header=fr.Headers(unread=["notes"]))
        assert fr.Reader(self.Count, fr.Csv(), table=cut).rows(b"Name,notes,N\na,x,1\n") == [self.Count("a", 1)]

    @pytest.mark.parametrize(
        ("keywords", "words"),
        [
            ({"header_row": 0}, "is no row of a grid"),
            ({"title": "T", "header_row": 2}, "one of the three"),
            ({"title": "T", "filled": (2, 3)}, "one of the three"),
            ({"above": 1, "title": "T"}, "above takes a header_row"),
            ({"above": 2, "header_row": 2}, "do not fit above"),
            ({"band": (-1, None)}, "is no columns of a grid"),
            ({"band": (2, 2)}, "is no columns of a grid"),
            ({"filled": (0, 3)}, "is no header's"),
            ({"ends": "notes"}, "not 'notes'"),
        ],
    )
    def test_a_cut_no_grid_has_is_refused_when_built(self, keywords: Mapping[str, typing.Any], words: str) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Cut(**keywords)


def test_a_misquoted_csv_reads_a_stray_quote_as_text() -> None:
    class Note(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        note: Annotated[str | None, Label("Note")]

    body = b'Name,Note\na,"ts." Holdings o"\nb,"x, y"\n'
    reader = fr.Reader(Note, fr.Csv(misquoted=True), table=fr.Cut())
    assert reader.rows(body) == [Note("a", 'ts. Holdings o"'), Note("b", "x, y")]
    assert fr.Reader(Note, fr.Csv(misquoted=True)).rows(b'Name,Note\na,b"c\n') == [Note("a", 'b"c')]
    with pytest.raises(ReadError):
        fr.Reader(Note, fr.Csv(), table=fr.Cut()).rows(body)


class TestLong:
    """Long's settings: several keys, spacers, scattered and beside columns, repeats."""

    class One(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        year: int
        value: float | None

    class Two(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        measure: str
        year: int
        value: float | None

    class Noted(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        note: Annotated[str | None, Label("Note")]
        year: int
        value: float | None

    class Placed(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        year: int
        n: int
        value: float | None

    _YEAR: typing.ClassVar = re.compile(r"\d{4}")
    _MEASURE: typing.ClassVar = re.compile(r"(?P<measure>[a-z_]+)_(?P<year>\d{4})")

    @pytest.mark.parametrize(
        ("row", "long", "body", "rows"),
        [
            (
                Two,
                fr.Long(keys=_MEASURE, key_count=2),
                b"Name,mv_2003,mv_2004,debt_2003\na,1,2,3\nb,,5,\n",
                [
                    Two("a", "mv", 2003, 1.0),
                    Two("a", "mv", 2004, 2.0),
                    Two("a", "debt", 2003, 3.0),
                    Two("b", "mv", 2003, None),
                    Two("b", "mv", 2004, 5.0),
                    Two("b", "debt", 2003, None),
                ],
            ),
            (
                One,
                fr.Long(keys=_YEAR, spacers=True),
                b"Name,2001,,2002\na,1,,2\n",
                [One("a", 2001, 1.0), One("a", 2002, 2.0)],
            ),
            (
                One,
                fr.Long(keys=_YEAR, scattered=True),
                b"2001,Name,2002\n1,a,2\n",
                [One("a", 2001, 1.0), One("a", 2002, 2.0)],
            ),
            (
                Noted,
                fr.Long(keys=_YEAR, beside=["note"]),
                b"Name,2001,Note,2002\na,1,hi,2\n",
                [Noted("a", "hi", 2001, 1.0), Noted("a", "hi", 2002, 2.0)],
            ),
            (
                Noted,
                fr.Long(keys=_YEAR, beside=["note"]),
                b"Name,2001,2002\na,1,2\n",
                [Noted("a", None, 2001, 1.0), Noted("a", None, 2002, 2.0)],
            ),
            (
                One,
                fr.Long(keys=_YEAR, empty_cells="drop"),
                b"Name,2001,2002\na,1,\nb,,\n",
                [One("a", 2001, 1.0)],
            ),
        ],
        ids=["several keys", "spacers", "scattered", "beside", "beside lacked", "drop"],
    )
    def test_a_long_table_reads_under_each_switch(
        self, row: type[msgspec.Struct], long: fr.Long, body: bytes, rows: list[msgspec.Struct]
    ) -> None:
        assert fr.Reader(row, fr.Csv(), table=fr.Cut(), shape=long).rows(body) == rows

    @pytest.mark.parametrize("empty_cells", ["keep", "drop"])
    def test_a_value_cell_that_is_a_word_for_none_is_empty(self, empty_cells: Literal["keep", "drop"]) -> None:
        body = b"Name,2001,2002\na,1,NA\nb,NA,\n"
        long = fr.Long(keys=self._YEAR, empty_cells=empty_cells)
        reader = fr.Reader(self.One, fr.Csv(), shape=long, null_values=["NA"])
        one = self.One
        kept = [one("a", 2001, 1.0), one("a", 2002, None), one("b", 2001, None), one("b", 2002, None)]
        expected = kept if empty_cells == "keep" else kept[:1]
        assert reader.rows(body) == expected

    def test_a_key_written_twice_is_two_keys_by_their_place_where_headings_repeat(self) -> None:
        long = fr.Long(keys=re.compile(r"(?P<year>\d{4})"), key_count=2, repeats=True)
        rows = fr.Reader(self.Placed, fr.Csv(), shape=long).rows(b"Name,2001,2001\na,1,2\n")
        assert rows == [self.Placed("a", 2001, 1, 1.0), self.Placed("a", 2001, 2, 2.0)]

    def test_a_long_table_read_by_key_holds_a_key_s_rows_together(self) -> None:
        long = fr.Long(keys=re.compile(r"(?P<year>\d{4})"), key_count=2, repeats=True, by_key=True)
        rows = fr.Reader(self.Placed, fr.Csv(), shape=long).rows(b"Name,2001,2002\na,1,2\nb,3,4\n")
        assert [(row.name, row.year) for row in rows] == [("a", 2001), ("b", 2001), ("a", 2002), ("b", 2002)]

    def test_a_preamble_s_header_opens_with_the_first_column_no_stage_states(self) -> None:
        class Columned(msgspec.Struct, frozen=True, gc=False):
            table: str
            column: int
            series: str
            unit: str

        reader = fr.Reader(Columned, fr.Csv(), table=fr.Given({"table": "F101"}, table=fr.Preamble()))
        assert reader.rows(b"Title\ncolumn,series,unit\n1,FL1,usd\n") == [Columned("F101", 1, "FL1", "usd")]

    @pytest.mark.parametrize(
        ("row", "long", "body", "error", "words"),
        [
            (Two, fr.Long(keys=_MEASURE, key_count=2), b"Name,mv_2003,mv_2003\na,1,2\n", UnknownLayoutError, "twice"),
            (Two, fr.Long(keys=_MEASURE, key_count=2), b"Name,mv_x\na,1\n", UnknownLayoutError, "are not keys"),
            (
                One,
                fr.Long(keys=_YEAR, spacers=True),
                b"Name,2001,,2002\na,1,x,2\n",
                ReadError,
                r"^a column with no heading holds a cell: row 2$",
            ),
            (One, fr.Long(keys=_YEAR, scattered=True), b"Name,2001,Name\na,1,b\n", UnknownLayoutError, "no one 'Name'"),
            (
                Noted,
                fr.Long(keys=_YEAR, beside=["note"]),
                b"Name,Note,2001,Note\na,x,1,y\n",
                UnknownLayoutError,
                "has 2 'Note' columns",
            ),
            (
                Two,
                fr.Long(keys=re.compile(r"(?P<measure>[a-z]*)_(?P<year>\d{4})"), key_count=2),
                b"Name,_2001\na,1\n",
                UnknownLayoutError,
                r"name no measure, which every row holds",
            ),
        ],
        ids=[
            "a key twice",
            "no key",
            "a spacer holding a cell",
            "scattered twice",
            "beside twice",
            "no text",
        ],
    )
    def test_a_long_table_is_refused_for(
        self, row: type[msgspec.Struct], long: fr.Long, body: bytes, error: type[ReadError], words: str
    ) -> None:
        with pytest.raises(error, match=words):
            fr.Reader(row, fr.Csv(), shape=long, empty=True).rows(body)

    def test_a_header_and_no_rows_is_refused_unless_the_reader_takes_a_table_of_none(self) -> None:
        with pytest.raises(EmptyBodyError, match=r"^the body is a header and no rows$"):
            fr.Reader(self.One, fr.Csv(), shape=fr.Long(keys=self._YEAR)).rows(b"Name,2001\n")
        assert fr.Reader(self.One, fr.Csv(), shape=fr.Long(keys=self._YEAR), empty=True).rows(b"Name,2001\n") == []

    def test_rows_whose_every_value_is_dropped_are_an_answer_of_no_rows(self) -> None:
        # The reader's empty judges the wide table the finder found: it has rows, though none of them a value.
        long = fr.Long(keys=self._YEAR, empty_cells="drop")
        assert fr.Reader(self.One, fr.Csv(), shape=long, null_values=["-"]).rows(b"Name,2001,2002\na,,-\n") == []

    def test_a_header_of_no_keys_over_rows_is_an_answer_of_no_rows(self) -> None:
        assert fr.Reader(self.One, fr.Csv(), shape=fr.Long(keys=self._YEAR)).rows(b"Name\na\n") == []

    def test_a_sheet_s_key_is_its_header_text_typed_as_the_key_field(self) -> None:
        body = workbook({"S": [["Name", "2001", "2002"], ["a", 1, 2.5]]})
        reader = fr.Reader(self.One, fr.Sheet(sheet="S"), shape=fr.Long(keys=self._YEAR))
        assert reader.rows(body) == [self.One("a", 2001, 1.0), self.One("a", 2002, 2.5)]

    def test_a_long_shape_no_table_has_is_refused_when_built(self) -> None:
        with pytest.raises(LayoutError, match="at least one key"):
            fr.Long(keys=self._YEAR, key_count=0)
        with pytest.raises(LayoutError, match="kept or dropped"):
            fr.Long(keys=self._YEAR, empty_cells="skip")  # ty: ignore[invalid-argument-type] (refused)

    @pytest.mark.parametrize(
        ("row", "long", "words"),
        [
            (Noted, fr.Long(keys=_YEAR, beside=["nope"]), r"beside names \['nope'\]"),
            (Two, fr.Long(keys=re.compile(r"(?P<year>\d{4})"), key_count=2), r"the key fields \['measure'\] are named"),
        ],
    )
    def test_a_long_shape_its_row_does_not_fit_is_refused_when_built(
        self, row: type[msgspec.Struct], long: fr.Long, words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(row, fr.Csv(), shape=long)


class TestFound:
    """FoundTable's export as Found: its header found by the key field's words below any titles."""

    class Filer(msgspec.Struct, frozen=True, gc=False):
        cik: Annotated[str, Label("CIK", alternatives=("Cik",))]
        name: Annotated[str | None, Label("Name")]
        n: Annotated[int | None, Label("N")]

    class Requested(msgspec.Struct, frozen=True, gc=False):
        cik: Annotated[str, Label("CIK")]
        kind: str | None

    @pytest.mark.parametrize(
        ("body", "outcome"),
        [
            (b"Report\n\nName,CIK,N\na,1,2\n---,---,---\nb,3,\n", [Filer("1", "a", 2), Filer("3", "b", None)]),
            (b"Title\nCik,N\n1,2\n", [Filer("1", None, 2)]),
            (b"CIK,N\n", (EmptyBodyError, "the body is a header and no rows")),
            (b"Name,N\na,1\n", (UnknownLayoutError, "the file has no header naming cik: it is not a Filer file")),
            (b"CIK,Bogus\n1,2\n", (UnknownLayoutError, "the header names columns the row does not declare: ['Bogus']")),
            (b"CIK,CIK\n1,2\n", (UnknownLayoutError, "the header names one field twice: ['CIK', 'CIK']")),
            (b"CIK,N\n1\n", (RaggedRowError, "row 2 has 1 cell, not the header's 2: ['1']")),
            (b"CIK,N,\n1,2,x\n", (ReadError, "row 2 holds a value under no label: ['1', '2', 'x']")),
            (b"CIK,N\n1,2,3\n", (ReadError, "row 2 holds a value under no label: ['1', '2', '3']")),
        ],
        ids=["titles, rules", "an alternative", "no rows", "no key", "a stray", "twice", "short", "unlabeled", "past"],
    )
    def test_an_export_reads_or_raises(self, body: bytes, outcome: object) -> None:
        try:
            got: object = fr.Reader(self.Filer, fr.Csv(), table=fr.Found(key="cik")).rows(body)
        except ReadError as e:
            got = (type(e), str(e))
        assert got == outcome

    def test_a_header_and_no_rows_is_an_answer_where_the_reader_takes_one(self) -> None:
        assert fr.Found(key="cik").vouches is False
        assert fr.Reader(self.Filer, fr.Csv(), table=fr.Found(key="cik"), empty=True).rows(b"Title\nCIK,N\n") == []

    def test_an_error_names_the_row_and_its_cells(self) -> None:
        reader = fr.Reader(self.Filer, fr.Csv(), table=fr.Found(key="cik"))
        with pytest.raises(RaggedRowError, match=r"^row 3 has 1 cell, not the header's 2: \['1'\]$"):
            reader.rows(b"Title\nCIK,N\n1\n")
        with pytest.raises(ReadError, match=r"^row 2 holds a value under no label: \['1', '2', 'x'\]$"):
            reader.rows(b"CIK,N,\n1,2,x\n")

    def test_a_section_line_states_its_field_for_the_rows_below(self) -> None:
        body = b"CIK\n1\nRequest Type: FOIA\n2\n3\nRequest Type: X ,\n4\n"
        found = fr.Found(key="cik", section="Request Type: ", section_field="kind")
        rows = fr.Reader(self.Requested, fr.Csv(), table=found).rows(body)
        assert rows == [
            self.Requested("1", None),
            self.Requested("2", "FOIA"),
            self.Requested("3", "FOIA"),
            self.Requested("4", "X"),
        ]
        assert [row.kind for row in rows] == [None, "FOIA", "FOIA", "X"]

    @pytest.mark.parametrize(("body", "read"), [(b",CIK,N\n1,a,2\n2,b,3\n", True), (b",CIK,N\nx,a,2\n", False)])
    def test_an_unlabeled_first_column_of_whole_numbers_numbers_the_rows(self, body: bytes, *, read: bool) -> None:
        reader = fr.Reader(self.Filer, fr.Csv(), table=fr.Found(key="cik", numbered_rows=True))
        if read:
            assert reader.rows(body) == [self.Filer("a", None, 2), self.Filer("b", None, 3)]
        else:
            with pytest.raises(ReadError, match="under no label"):
                reader.rows(body)

    def test_a_heading_folds_each_header_cell(self) -> None:
        reader = fr.Reader(self.Filer, fr.Csv(), table=fr.Found(key="cik", heading=str.upper))
        assert reader.rows(b"cik,n\n1,2\n") == [self.Filer("1", None, 2)]

    def test_an_open_header_reads_each_cell_as_its_column_for_a_shape(self) -> None:
        class Field(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            field: str
            value: str | None

        long = fr.Long(keys=re.compile(r"[A-Z]\w*"))
        reader = fr.Reader(Field, fr.Csv(), table=fr.Found(key="name", open=True), shape=long)
        assert reader.rows(b"Roster\nName,Phone,,Fax\na,1,,2\n") == [
            Field("a", "Phone", "1"),
            Field("a", "Fax", "2"),
        ]

    def test_a_sheet_export_reads_its_rows_below_its_titles(self) -> None:
        class Named(msgspec.Struct, frozen=True, gc=False):
            cik: Annotated[str, Label("CIK")]
            name: Annotated[str | None, Label("Name")]

        body = workbook({"S": [["Title"], [None], ["Name", "CIK"], ["a", "x1"], [None, None], ["b", "x2"]]})
        rows = fr.Reader(Named, fr.Sheet(), table=fr.Found(key="cik")).rows(body)
        assert rows == [Named("x1", "a"), Named("x2", "b")]

    @pytest.mark.parametrize(
        ("found", "words"),
        [
            (fr.Found(key="nope"), "is no field read from a column"),
            (fr.Found(key="cik", section="Type: ", section_field="nope"), "is no field of the row"),
        ],
    )
    def test_a_found_table_its_row_has_not_is_refused_when_built(self, found: fr.Found, words: str) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(self.Filer, fr.Csv(), table=found)

    def test_a_section_without_its_field_or_a_word_two_fields_share_is_refused(self) -> None:
        with pytest.raises(LayoutError, match="go together"):
            fr.Found(key="cik", section="Type: ")
        with pytest.raises(LayoutError, match="go together"):
            fr.Found(key="cik", section_field="kind")
        with pytest.raises(LayoutError, match=r"^a section's prefix is the text its rows open with, not '': "):
            fr.Found(key="cik", section="", section_field="kind")
        assert (fr.Found(key="cik").section, fr.Found(key="cik").section_field) == (None, None)

        class Shared(msgspec.Struct, frozen=True):
            a: Annotated[str, Label("a", alternatives=("b",))]
            b: str

        with pytest.raises(LayoutError, match="two fields share a label"):
            fr.Reader(Shared, fr.Csv(), table=fr.Found(key="a")).rows(b"a\nx\n")


class _Sale(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Format("%m/%d/%Y")]
    region: str
    store: str
    units: int
    price: float | None


_SALES = b"""SALES REPORT   DAY 11/06/2026   PAGE 1

 STORE      UNITS   UNIT
             SOLD  PRICE
-------------------------
REGION NORTH
 MAIN ST       12   1.50
 MILL           3   n.a.
SALES REPORT   DAY 11/06/2026   PAGE 2
 STORE      UNITS   UNIT
             SOLD  PRICE
REGION SOUTH
 PIER           7   2.25
"""


class _Shares(msgspec.Struct, frozen=True, gc=False):
    holder: str
    month: Annotated[dt.date, Format("%Y-%m")]
    value: float
    share: float | None


_HELD = b"""HOLDER  2026-02  2026-01
Japan   1.5 10   2.5 20
Peru    3.5 30   4.5 -

HOLDER  2025-12
Japan   5.5 50
"""


class TestReport:
    """ReportFile's report as Text and Report, and KeyedReport's as Keyed."""

    _LINE: typing.ClassVar = re.compile(r" (?P<store>\S+(?: \S+)*) +(?P<units>-?[0-9][0-9,]*) +(?P<price>\S+) *")
    _HEADER_LINES: typing.ClassVar = (re.compile(r" STORE +UNITS +UNIT *"), re.compile(r" +SOLD +PRICE *"))
    _FRAMING: typing.ClassVar = (
        re.compile(r"SALES REPORT +DAY (?P<day>\d\d/\d\d/\d{4}) +PAGE +\d+"),
        re.compile(r"REGION (?P<region>[A-Z]+)"),
        re.compile(r"-+"),
    )

    @pytest.fixture(autouse=True, params=["polars", "python"])
    def engine(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
        """Read each report both ways: polars' engine every line at once, Python's line by line."""
        if request.param == "python":
            for module in ("_reports", "_columns"):  # a report's lines, and a keyed report's cells
                monkeypatch.setattr(f"flatread.{module}._polars_lines", lambda *_: None)

    @staticmethod
    def _sales(**report: typing.Any) -> fr.Report:  # noqa: ANN401 (Report's settings)
        sales = fr.Report(line=TestReport._LINE, header_lines=TestReport._HEADER_LINES, framing=TestReport._FRAMING)
        return dataclasses.replace(sales, **report)

    def test_rows_are_read_among_their_framing(self) -> None:

        reader = fr.Reader(_Sale, fr.Text(blank_rows="drop"), table=self._sales(), null_values=["n.a."])
        assert reader.rows(_SALES) == [
            _Sale(dt.date(2026, 11, 6), "NORTH", "MAIN ST", 12, 1.5),
            _Sale(dt.date(2026, 11, 6), "NORTH", "MILL", 3, None),
            _Sale(dt.date(2026, 11, 6), "SOUTH", "PIER", 7, 2.25),
        ]
        assert len(reader.rows(_SALES)) == 3

    def test_a_line_of_no_kind_raises_naming_it(self) -> None:

        reader = fr.Reader(_Sale, fr.Text(blank_rows="drop"), table=self._sales(), null_values=["n.a."])
        with pytest.raises(
            ReadError, match=r"^line 8 ' MILL n\.a\.' is neither a row nor a line framing the table$"
        ) as e:
            reader.rows(_SALES.replace(b" MILL           3   n.a.", b" MILL n.a."))
        assert e.value.row == 8

    def test_a_report_cut_short_of_its_last_line_raises(self) -> None:

        last_line = re.compile(r" +\*+ END OF REPORT \*+ *")
        reader = fr.Reader(
            _Sale, fr.Text(blank_rows="drop"), table=self._sales(last_line=last_line), null_values=["n.a."]
        )
        ended = _SALES + b"  ***** END OF REPORT *****\n\n"
        assert reader.rows(ended) == [
            _Sale(dt.date(2026, 11, 6), "NORTH", "MAIN ST", 12, 1.5),
            _Sale(dt.date(2026, 11, 6), "NORTH", "MILL", 3, None),
            _Sale(dt.date(2026, 11, 6), "SOUTH", "PIER", 7, 2.25),
        ]
        with pytest.raises(TruncatedFileError, match=r"the report ends with ' PIER .*': it was cut"):
            reader.rows(_SALES)

    def test_a_report_of_no_rows_is_one_where_the_reader_takes_none(self) -> None:

        framing = (*self._FRAMING, re.compile(r"NO SALES"))
        report = fr.Report(line=self._LINE, header_lines=self._HEADER_LINES, framing=framing)
        empty = _SALES.split(b"REGION NORTH")[0] + b"NO SALES\n"
        assert fr.Reader(_Sale, fr.Text(blank_rows="drop"), table=report, empty=True).rows(empty) == []
        with pytest.raises(EmptyBodyError, match=r"^the report holds no rows$"):
            fr.Reader(_Sale, fr.Text(blank_rows="drop"), table=report).rows(empty)
        with pytest.raises(UnknownLayoutError, match="no column header"):
            fr.Reader(_Sale, fr.Text(), table=report, empty=True).rows(
                b"SALES REPORT   DAY 11/06/2026   PAGE 1\nNO SALES\n"
            )

    def test_a_format_checks_its_lines_by_subclassing(self) -> None:

        @dataclasses.dataclass(frozen=True, kw_only=True)
        class Counted(fr.Report):
            @typing.override
            def check_lines(self, read: Sequence[tuple[int, re.Match[str]]]) -> None:
                super().check_lines(read)
                if (rows := sum(match.re is self.line for _, match in read)) != int(read[-1][1][1]):
                    msg = f"the report counts {read[-1][1][1]} stores, and holds {rows}"
                    raise ReadError(msg)

        report = Counted(
            line=self._LINE,
            header_lines=self._HEADER_LINES,
            framing=self._FRAMING,
            last_line=re.compile(r"STORES +(\d+)"),
        )
        reader = fr.Reader(_Sale, fr.Text(blank_rows="drop"), table=report, null_values=["n.a."])
        assert len(reader.rows(_SALES + b"STORES 3\n")) == 3
        with pytest.raises(ReadError, match="the report counts 4 stores, and holds 3"):
            reader.rows(_SALES + b"STORES 4\n")

    def test_a_format_reads_a_line_of_its_own_by_subclassing(self) -> None:
        class Coded(msgspec.Struct, frozen=True, gc=False):
            name: str
            n: int

        @dataclasses.dataclass(frozen=True, kw_only=True)
        class Folded(fr.Report):  # each row written over two lines, its name above its number
            @typing.override
            def rows(
                self, lines: Sequence[str], numbers: Sequence[int]
            ) -> tuple[list[tuple[dict[str, str | None], int]], list[tuple[int, re.Match[str]]]]:
                joined = [f"{name} {n}" for name, n in zip(lines[::2], lines[1::2], strict=True)]
                return super().rows(joined, numbers[::2])

        reader = fr.Reader(Coded, fr.Text(), table=Folded(line=re.compile(r"(?P<name>\S+) (?P<n>\d+)")))
        assert reader.rows(b"abc\n1\ndef\n2\n") == [Coded("abc", 1), Coded("def", 2)]

    def test_kinds_polars_reads_alone_but_not_in_one_pass_are_read_line_by_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Sold(msgspec.Struct, frozen=True, gc=False):
            region: str
            store: str

        sold, region = re.compile(r"(?P<store>[a-z]+) [0-9]+"), re.compile(r"REGION (?P<region>[A-Z]+)")
        assert _alternation((sold, re.compile("(?=b)b"))) is None  # a look-ahead, which polars' engine lacks
        reader = fr.Reader(Sold, fr.Text(), table=fr.Report(sold, framing=[region]))
        body, expected = b"REGION NORTH\nmain 12\nmill 3\n", [Sold("NORTH", "main"), Sold("NORTH", "mill")]
        assert reader.rows(body) == expected  # in one pass
        compiles = StringNameSpace.contains

        def contains(self: StringNameSpace, pattern: str, *, literal: bool = False, strict: bool = True) -> pl.Series:
            if "(?P<k0>" in pattern:  # the kinds' alternation, refused as polars refuses one past the size it compiles
                msg = "regex error: Compiled regex exceeds size limit of 10485760 bytes."
                raise pl.exceptions.ComputeError(msg)
            return compiles(self, pattern, literal=literal, strict=strict)

        monkeypatch.setattr(StringNameSpace, "contains", contains)
        _alternation.cache_clear()  # the alternation read above, compiled
        try:
            assert _alternation((sold, region)) is None
            with mock.patch.object(fr.Report, "rows", autospec=True, side_effect=fr.Report.rows) as rows:
                assert reader.rows(body) == expected
            assert rows.call_count == 1  # Python's engine read the lines one by one
        finally:
            _alternation.cache_clear()  # the alternation refused here

    def test_thousands_cleans_a_report_s_numbers_naming_the_line(self) -> None:

        reader = fr.Reader(
            _Sale, fr.Text(blank_rows="drop"), table=self._sales(), cells=[fr.Thousands()], null_values=["n.a."]
        )
        assert reader.rows(_SALES.replace(b"MAIN ST       12", b"MAIN ST    1,200"))[0].units == 1200
        with pytest.raises(ReadError, match=r"the 'units' cell '12,00' is not a whole number: row 7$"):
            reader.rows(_SALES.replace(b"MAIN ST       12", b"MAIN ST    12,00"))

    def test_a_preamble_is_dropped_to_the_header_s_first_run(self) -> None:

        body = (
            b"anything, ( at all\n STORE      UNITS   UNIT\n             SOLD  PRICE\n"
            b"SALES REPORT   DAY 11/06/2026   PAGE 1\nREGION NORTH\n MAIN ST       12   1.50\n"
        )
        reader = fr.Reader(_Sale, fr.Text(), table=self._sales(preamble=True))
        assert reader.rows(body) == [_Sale(dt.date(2026, 11, 6), "NORTH", "MAIN ST", 12, 1.5)]
        assert len(reader.rows(body)) == 1
        with pytest.raises(UnknownLayoutError, match="holds no run of the header's lines"):
            reader.rows(b"anything at all\n")

    def test_a_line_holding_a_nul_holds_it_as_its_text(self) -> None:
        class Coded(msgspec.Struct, frozen=True, gc=False):
            name: str
            n: int

        report = fr.Report(line=re.compile(r"(?P<name>\S+) +(?P<n>\d+)"))
        for text in (fr.Text(), fr.Text(universal_newlines=True)):
            reader = fr.Reader(Coded, text, table=report)
            assert reader.rows(b"abc 1\nd\x00f 2\n") == [Coded("abc", 1), Coded("d\x00f", 2)]
            with pytest.raises(EncodingError, match=r"^the body is not UTF-8: 'utf-8' codec can't decode byte 0xe9"):
                reader.rows(b"abc 1\nd\x00\xe9 2\n")

    def test_a_blank_line_is_refused_skipped_or_read_as_its_format_says(self) -> None:
        class Word(msgspec.Struct, frozen=True, gc=False):
            word: str

        report = fr.Report(line=re.compile(r"(?P<word>\w+)"), framing=[re.compile("")])
        with pytest.raises(ReadError, match=r"^line 2 is blank, which the report's format refuses: ") as caught:
            fr.Reader(Word, fr.Text(), table=report).rows(b"a\n \nb\n")
        assert caught.value.row == 2
        for blank_rows in ("drop", "keep"):  # skipped, or read as framing
            assert fr.Reader(Word, fr.Text(blank_rows=blank_rows), table=report).rows(b"a\n\nb\n") == [
                Word("a"),
                Word("b"),
            ]
        strict = fr.Report(line=re.compile(r"(?P<word>\w+)"))
        with pytest.raises(ReadError, match=r"^line 2 '' is neither a row"):
            fr.Reader(Word, fr.Text(blank_rows="keep"), table=strict).rows(b"a\n\nb\n")

    @pytest.mark.parametrize("parser", [fr.Text, fr.Csv], ids=["Text", "Csv"])
    @pytest.mark.parametrize("blank", [b"   ", b" \t "], ids=["spaces", "a tab"])
    def test_a_blank_line_is_one_of_whitespace_alone_as_a_printed_report_s(
        self, parser: type[fr.Text | fr.Csv], blank: bytes
    ) -> None:
        # Under any other finder, a blank line is an empty one: a one-column CSV's line of spaces is that text.
        class Word(msgspec.Struct, frozen=True, gc=False):
            word: str

        report = fr.Report(line=re.compile(r"(?P<word>\w+)"))
        body = b"a\n" + blank + b"\nb\n"
        with pytest.raises(ReadError, match=r"^line 2 is blank, which the report's format refuses: "):
            fr.Reader(Word, parser(), table=report).rows(body)
        assert fr.Reader(Word, parser(blank_rows="drop"), table=report).rows(body) == [Word("a"), Word("b")]
        with pytest.raises(ReadError, match=rf"^line 2 {re.escape(repr(blank.decode()))} is neither a row"):
            fr.Reader(Word, parser(blank_rows="keep"), table=report).rows(body)  # handed to the patterns

    def test_text_lines_split_at_a_lone_cr_too_in_utf_8_alone(self) -> None:
        class Word(msgspec.Struct, frozen=True, gc=False):
            word: str

        report = fr.Report(line=re.compile(r"(?P<word>[^ ]+)"))
        reader = fr.Reader(Word, fr.Text(universal_newlines=True), table=report)
        assert reader.rows(b"\xef\xbb\xbfa\rb\r\nc\nd\r") == [Word("a"), Word("b"), Word("c"), Word("d")]
        # Each is a character of its line, where str.splitlines breaks at it (a cp1252 ellipsis, read as latin-1, too).
        text = "a\x0bb\x0cc\x1cd\x1de\x1ef\x85g\u2028h\u2029i"
        assert reader.rows(f"{text}\n".encode()) == [Word(text)]
        with pytest.raises(EncodingError, match=r"^the body is not UTF-8: ") as caught:  # as Text() refuses it
            reader.rows(b"Wait\x85 more\n")
        assert type(caught.value) is EncodingError
        with pytest.raises(ReadError, match="always ends its last line"):
            fr.Reader(Word, fr.Text(final_line_ending=True), table=report).rows(b"a")
        with pytest.raises(EmptyBodyError, match=r"^the body is empty$"):
            reader.rows(b" \n")

    @pytest.mark.parametrize(
        ("report", "words"),
        [
            ({"line": "nope"}, "compiled from str"),
            ({"line": re.compile("x"), "preamble": True}, "it names none"),
        ],
    )
    def test_a_report_no_file_has_is_refused_when_built(self, report: Mapping[str, typing.Any], words: str) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Report(**report)

    def test_a_report_whose_groups_are_not_its_fields_is_refused(self) -> None:

        stray = self._sales(framing=(*self._FRAMING, re.compile(r"CLERK (?P<clerk>\w+)")))
        both = self._sales(framing=(*self._FRAMING, re.compile(r"STORE (?P<store>\w+)")))
        with pytest.raises(LayoutError, match=r"the report's groups \['clerk'\] name no field of the row"):
            fr.Reader(_Sale, fr.Text(), table=stray).rows(_SALES)
        with pytest.raises(LayoutError, match=r"the fields \['store'\] are both a row's cells and stated"):
            fr.Reader(_Sale, fr.Text(), table=both).rows(_SALES)

    def test_a_keyed_report_reads_long(self) -> None:

        reader = fr.Reader(
            _Shares,
            fr.Text(blank_rows="drop"),
            table=fr.Report(
                line=re.compile(r"(?P<holder>[A-Z][a-z]+) +(?P<value>[-0-9. ]+?) *"),
                framing=[re.compile(r"HOLDER +(?P<month>\S.*?) *")],
            ),
            shape=fr.Keyed(key="month"),
            null_values=["-"],
        )
        assert reader.rows(_HELD) == [
            _Shares("Japan", dt.date(2026, 2, 1), 1.5, 10.0),
            _Shares("Japan", dt.date(2026, 1, 1), 2.5, 20.0),
            _Shares("Peru", dt.date(2026, 2, 1), 3.5, 30.0),
            _Shares("Peru", dt.date(2026, 1, 1), 4.5, None),
            _Shares("Japan", dt.date(2025, 12, 1), 5.5, 50.0),
        ]
        with pytest.raises(RaggedRowError, match=r"^row 3 holds 3 values, not 4: 2 for each key above it$"):
            reader.rows(_HELD.replace(b"4.5 -", b"4.5"))

    def test_a_keyed_report_finds_its_keys_by_their_own_cell(self) -> None:
        class Row(msgspec.Struct, frozen=True, gc=False):
            name: str
            year: int
            value: str

        report = fr.Report(
            line=re.compile(r"(?P<name>[a-z]+)\s+(?P<value>.*)"), framing=[re.compile(r"Name\s+(?P<year>.*)")]
        )
        keyed = fr.Keyed(cell=re.compile(r"x\d+", re.IGNORECASE), key_cell=re.compile(r"\d+"))
        reader = fr.Reader(Row, fr.Text(), table=report, shape=keyed)
        assert reader.rows(b"Name 2020 2021\nabc X1 x2\n") == [Row("abc", 2020, "X1"), Row("abc", 2021, "x2")]

    def test_a_keyed_report_s_patterns_mean_what_python_s_mean(self) -> None:
        class Row(msgspec.Struct, frozen=True, gc=False):
            name: str
            year: int
            value: str

        report = fr.Report(
            line=re.compile(r"(?P<name>[a-z]+)\s+(?P<value>.*)"), framing=[re.compile(r"Name\s+(?P<year>.*)")]
        )
        expected = [Row("abc", 2020, "1"), Row("abc", 2021, "2")]
        looking = fr.Keyed(cell=re.compile(r"(?<=x)\d"), key_cell=re.compile(r"\d{4}(?= |$)"))  # look-arounds
        assert fr.Reader(Row, fr.Text(), table=report, shape=looking).rows(b"Name 2020 2021\nabc x1 x2\n") == expected
        spaced = fr.Keyed(cell=re.compile(r"[^\s]+"))  # U+001F is a space to Python's \s, and to none of polars'
        assert fr.Reader(Row, fr.Text(), table=report, shape=spaced).rows(b"Name 2020 2021\nabc 1\x1f2\n") == expected

    def test_a_keyed_report_its_row_does_not_fit_is_refused(self) -> None:
        class Row(msgspec.Struct, frozen=True, gc=False):
            name: str
            value: str

        report = fr.Report(line=re.compile(r"(?P<name>[a-z]+)\s+(?P<value>.*)"))
        for keyed, words in [
            (fr.Keyed(key="nope"), "no field of the row"),
            (fr.Keyed(key="value"), "a value field after it"),
        ]:
            with pytest.raises(LayoutError, match=words):  # when the reader is built
                fr.Reader(Row, fr.Text(), table=report, shape=keyed)
        with pytest.raises(LayoutError, match="reads text lines, not a sheet's cells"):  # as it reads the sheet
            fr.Reader(Row, fr.Sheet(sheet="S"), shape=fr.Keyed(key="name")).rows(
                workbook({"S": [["name", "value"], ["a", "1"]]})
            )


class TestARepeatedLabel:
    """A label two fields share is two columns, by place: a header that writes ``%`` twice."""

    class Change(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("name")]
        month: Annotated[float, Label("%")]
        year: Annotated[float | None, Label("%")] = None

    def test_a_csv_s_and_a_sheet_s_repeated_heading_is_each_field_s_by_place(self) -> None:
        body = b"name,%,%\nx,1,2\n"
        assert fr.Reader(self.Change, fr.Csv()).rows(body) == [self.Change("x", 1, 2)]
        sheet = workbook({"S": [["name", "%", "%"], ["x", 1, 2]]})
        assert fr.Reader(self.Change, fr.Sheet(sheet="S")).rows(sheet) == [self.Change("x", 1, 2)]
        assert fr.Reader(self.Change, fr.Csv(), table=fr.Cut()).rows(body) == [self.Change("x", 1, 2)]

    def test_a_published_header_lacking_one_of_them_reads_the_other(self) -> None:
        rule = fr.Headers(lacking=[(), ("year",)])
        reader = fr.Reader(self.Change, fr.Csv(), table=fr.Header(header=rule))
        assert reader.rows(b"name,%\nx,1\n") == [self.Change("x", 1, None)]
        assert reader.rows(b"name,%,%\nx,1,2\n") == [self.Change("x", 1, 2)]
        with pytest.raises(
            UnknownLayoutError, match=r"is none of the file's \[\['name', '%', '%'\], \['name', '%'\]\]"
        ):
            reader.rows(b"name,%,%,%\nx,1,2,3\n")

    def test_an_error_shows_the_label_as_written(self) -> None:
        with pytest.raises(ReadError, match=r"^the '%' cell 'z' is not a number: row 2$") as caught:
            fr.Reader(self.Change, fr.Csv()).rows(b"name,%,%\nx,1,z\n")
        assert caught.value.label == "%"
        with pytest.raises(UnknownLayoutError, match=r"^the header \['name', '%'\] is not \['name', '%', '%'\]$"):
            fr.Reader(self.Change, fr.Csv()).rows(b"name,%\nx,1\n")

    def test_a_header_read_by_name_tells_no_two_fields_apart_by_one_label(self) -> None:
        with pytest.raises(LayoutError, match="two fields share a label"):
            fr.Reader(self.Change, fr.Csv(), table=fr.Header(header=fr.Named()))

    class Stamps(msgspec.Struct, frozen=True, gc=False):
        opened: Annotated[dt.date, Label("Date"), Format("%m/%d/%Y")]
        closed: Annotated[dt.date, Label("Date"), Format("%m/%d/%Y")]
        held: Annotated[bool, Label("Y/N"), Flag(true="Y", false="N")]
        sold: Annotated[bool, Label("Y/N"), Flag(true="Y", false="N")]

    @pytest.mark.parametrize(
        ("row", "message", "label"),
        [
            (
                b"01/02/2026,13/45/2026,Y,N",
                "the 'Date' cell '13/45/2026' is not a date written %m/%d/%Y: row 2",
                "Date",
            ),
            (b"01/02/2026,01/03/2026,Y,maybe", "the 'Y/N' cell 'maybe' is not 'Y' or 'N': row 2", "Y/N"),
        ],
        ids=["a date", "a flag"],
    )
    def test_a_date_s_and_a_flag_s_error_shows_the_label_as_written(self, row: bytes, message: str, label: str) -> None:
        sheet = workbook({"S": [["Date", "Date", "Y/N", "Y/N"], row.decode().split(",")]})
        for reader, body in (
            (fr.Reader(self.Stamps, fr.Csv()), b"Date,Date,Y/N,Y/N\n" + row + b"\n"),
            (fr.Reader(self.Stamps, fr.Csv(), cells=[fr.Padded()]), b"Date,Date,Y/N,Y/N\n" + row + b"\n"),
            (fr.Reader(self.Stamps, fr.Sheet()), sheet),
        ):
            with pytest.raises(ReadError) as caught:
                reader.rows(body)
            assert (str(caught.value), caught.value.label) == (message, label)

    def test_a_cleaner_is_handed_the_label_as_written(self) -> None:
        seen = []

        class Spy:
            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                seen.append((column.field, column.label))
                return cells

        assert fr.Reader(self.Change, fr.Csv(), cells=[Spy()]).rows(b"name,%,%\nx,1,2\n") == [self.Change("x", 1, 2)]
        assert seen == [("name", "name"), ("month", "%"), ("year", "%")]


class TestHtml:
    """HtmlFile's table as Html, on its tests' pages."""

    _HOLDINGS = fr.Reader(html.Holding, fr.Html())
    _ACME = html.Holding(1, dt.date(2025, 4, 24), "Acme", 4.5, held=True)

    @pytest.mark.parametrize(
        ("body", "rows"),
        [
            (
                html.page(html.ROW, (" 2 ", "\n 04/25/2025 ", "A <b>Muni</b>\n<div>Bond</div>", "  ", "N")),
                [_ACME, html.Holding(2, dt.date(2025, 4, 25), "A Muni Bond", None, held=False)],
            ),
            (html.page(html.ROW).replace(b"<tbody>", b"<tbody><tr></tr>"), [_ACME]),
            (
                html.page(html.ROW).replace(b"</tbody>", b"</tbody><tfoot><tr><td>total</td></tr></tfoot>"),
                [_ACME],
            ),
        ],
        ids=["clean", "a row of no cells", "a footer"],
    )
    def test_a_table_reads_its_body_rows_each_cell_as_its_text(self, body: bytes, rows: list[html.Holding]) -> None:
        assert self._HOLDINGS.rows(body) == rows

    @pytest.mark.parametrize(
        ("body", "error", "message"),
        [
            (b" \n", EmptyBodyError, "the body is empty"),
            (b"<p>no table</p>", UnknownLayoutError, "the page holds 0 of the file's tables, not one"),
            (
                html.page(html.ROW, tables=2),
                UnknownLayoutError,
                "the page holds 2 of the file's tables, not one",
            ),
            (b"<table></table>", ReadError, "the table has no row"),
            (
                html.page(header=("#", "Day")),
                UnknownLayoutError,
                "the header ['#', 'Day'] is not ['#', 'Date', 'Asset Name', 'Rate', 'Held']",
            ),
            (html.page(), EmptyBodyError, "the body is a header and no rows"),
            (
                html.page(html.ROW[:4]),
                RaggedRowError,
                (
                    "row 1 of the table under header ['#', 'Date', 'Asset Name', 'Rate', 'Held'] has 4 cells: "
                    "['1', '04/24/2025', 'Acme', '4.5']"
                ),
            ),
            (
                html.page(html.ROW, header=("#", "#", "Asset Name", "Rate", "Held")),
                UnknownLayoutError,
                "the table's header ['#', '#', 'Asset Name', 'Rate', 'Held'] names ['#'] more than once",
            ),
            (
                html.page(("<table><tr><td>1</td></tr></table>", *html.ROW[1:])),
                UnknownLayoutError,
                "the page holds 2 of the file's tables, not one",
            ),
            (
                html.page(html.ROW, ("1.5", *html.ROW[1:])),
                ReadError,
                "the '#' cell '1.5' is not a whole number: row 2",
            ),
            (
                html.page(html.ROW, ("1<sup>2</sup>", *html.ROW[1:])),
                ReadError,
                "row 2: its '#' cell holds the text runs ['1', '2'], not one",
            ),
            (
                html.page(html.ROW, (html.ROW[0], " ", *html.ROW[2:])),
                ReadError,
                (
                    "the ['Date'] columns have an empty cell, a short row or no column, and every cell holds a value: "
                    "row 2"
                ),
            ),
            (
                html.page(html.ROW).replace(b"</table>", b""),
                TruncatedFileError,
                "the page was cut: a <table> has no </table>",
            ),
        ],
        ids=[
            "empty",
            "no table",
            "two tables",
            "no row",
            "another header",
            "no rows",
            "ragged",
            "repeated",
            "nested",
            "a fraction",
            "two runs",
            "a blank date",
            "cut",
        ],
    )
    def test_a_page_of_another_shape_raises(self, body: bytes, error: type[ReadError], message: str) -> None:
        with pytest.raises(error, match=f"^{re.escape(message)}$") as caught:
            self._HOLDINGS.rows(body)
        assert type(caught.value) is error

    def test_a_format_narrows_its_selector(self) -> None:
        body = html.page(html.ROW, tables=2).replace(b"<table>", b'<table class="etf">', 1)
        assert len(fr.Reader(html.Holding, fr.Html(selector="table.etf")).rows(body)) == 1

    def test_a_reader_that_takes_no_rows_reads_no_table_as_none(self) -> None:
        reader = fr.Reader(html.Holding, fr.Html(), empty=True)
        frame = reader.frame(b"<p>none</p>")
        assert frame.is_empty()
        assert frame.columns == list(html.Holding.__struct_fields__)
        assert reader.rows(html.page()) == []

    def test_fields_sharing_a_cell_each_read_it_their_own_way(self) -> None:
        files = fr.Reader(html.File, fr.Html())
        page = html.linked
        empty = "the ['File'] columns have an empty cell, a short row or no column, and every cell holds a value: row 1"
        for cell, expected in [
            ('<a href="/a.zip">A <b>file</b></a>', [html.File("A file", "/a.zip", 7)]),
            ("A", (ReadError, empty)),
            (
                '<a href="/a">A</a><a href="/b">B</a>',
                (ReadError, "row 1: its 'File' cell holds 2 links, not one: 'AB'"),
            ),
            ("<a>A</a>", (ReadError, empty)),
        ]:
            try:
                got: object = files.rows(page(cell))
            except ReadError as e:
                got = (type(e), str(e))
            assert got == expected

    def test_a_label_written_twice_is_two_fields_by_place(self) -> None:
        head = b"<tr><th>LONG</th><th>%</th><th>SHORT</th><th>%</th></tr>"
        body = b"<table>" + head + b"<tr><td>4</td><td>0.5</td><td>2</td><td>0.25</td></tr></table>"
        assert fr.Reader(html.Shares, fr.Html()).rows(body) == [html.Shares(4, 0.5, 2, 0.25)]

    def test_a_wide_table_reads_long_each_value_one_text_run(self) -> None:
        class Rate(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[dt.date, Label("Date"), Format("%m/%d/%Y")]
            fund: str
            rate: float | None

        reader = fr.Reader(Rate, fr.Html(unread_cells="value"), shape=fr.Long(keys=re.compile("[A-Z]+")))
        page = html.page(("04/24/2025", "4.5", ""), header=("Date", "IBIT", "GBTC"))
        assert reader.rows(page) == [Rate(dt.date(2025, 4, 24), "IBIT", 4.5), Rate(dt.date(2025, 4, 24), "GBTC", None)]
        split = html.page(("04/24/2025", "4.<b>5</b>", ""), header=("Date", "IBIT", "GBTC"))
        with pytest.raises(ReadError, match=r"^row 1: its 'IBIT' cell holds the text runs \['4\.', '5'\], not one$"):
            reader.rows(split)
        as_text = fr.Reader(Rate, fr.Html(), shape=fr.Long(keys=re.compile("[A-Z]+")))
        assert as_text.rows(split)[0].rate == 4.5

    def test_a_cell_no_field_reads_is_dropped_by_a_header_rule(self) -> None:
        header = (*html.HEADER, "Follow")
        rule = fr.Header(header=fr.Headers(blank=["Follow"]))
        reader = fr.Reader(html.Holding, fr.Html(), table=rule)
        assert reader.rows(html.page((*html.ROW, " "), header=header))[0].name == "Acme"
        with pytest.raises(ReadError, match=r"^the 'Follow' column holds 'x', and it never holds a value: row 1$"):
            reader.rows(html.page((*html.ROW, "x"), header=header))

    def test_a_header_read_by_name_finds_a_label_s_alternative(self) -> None:
        class Named(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name", alternatives=("Asset",))]
            rate: Annotated[float, Label("Rate")]

        reader = fr.Reader(Named, fr.Html(), table=fr.Header(header=fr.Named()))
        body = html.page(("4.5", "Acme"), header=("Rate", "Asset"))
        assert reader.rows(body) == [Named("Acme", 4.5)]
        with pytest.raises(ReadError, match=r"^row 1: its 'Rate' cell holds the text runs"):
            reader.rows(html.page(("4<b>5</b>", "Acme"), header=("Rate", "Asset")))

    def test_a_format_lays_out_a_table_of_its_own_by_subclassing(self) -> None:
        class Dated(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[dt.date, Format("%m/%d/%Y")]
            name: Annotated[str, Label("Asset Name")]
            rate: Annotated[float, Label("Rate")]

        @dataclasses.dataclass(frozen=True, kw_only=True)
        class Titled(fr.Html):
            @typing.override
            def tables(self, doc: Element) -> list[Element]:
                return [table for table in super().tables(doc) if table.css("caption")]

            @typing.override
            def rows(self, table: Element) -> fx.HtmlRows:
                (caption,) = table.css("caption")
                header = ["Asset Name", "Rate"]
                found, numbers = fx.table_cells(table, header)
                return fx.HtmlRows(header, found, numbers, stated={"day": fx.cell_text(caption)})

            @typing.override
            def value(self, cell: Element, column: Column, read: fx.ReadContext) -> str:
                text = super().value(cell, column, read)
                if column.field == "rate" and not text.endswith("%"):
                    msg = f"{text!r} is no percent"
                    raise ValueError(msg)
                return text.removesuffix("%")

        reader = fr.Reader(Dated, Titled())
        body = (
            b"<table><tr><td>x</td></tr></table><table><caption>04/24/2025</caption>"
            b"<tr><th>Asset</th><th>Pct</th></tr><tr><td>Acme</td><td>4.5%</td></tr></table>"
        )
        assert reader.rows(body) == [Dated(dt.date(2025, 4, 24), "Acme", 4.5)]
        with pytest.raises(ReadError, match=r"^row 1: its 'Rate' cell '4\.5' is no percent$"):
            reader.rows(body.replace(b"4.5%", b"4.5"))
        stated = fx.HtmlRows([], [], []).stated  # by default none, read-only and shown as a dict
        assert (repr(stated), dict(stated)) == ("{}", {})
        with pytest.raises(TypeError):
            typing.cast("dict[str, str]", stated)["day"] = "04/24/2025"

    def test_a_cell_read_as_no_text_names_no_label_when_it_has_none(self) -> None:
        class Bare(msgspec.Struct, frozen=True, gc=False):
            count: Annotated[int, Label("")]

        with pytest.raises(ReadError, match=r"^row 1: its cell holds the text runs \['1', '2'\], not one$"):
            fr.Reader(Bare, fr.Html()).rows(b"<table><tr><th></th></tr><tr><td>1<b>2</b></td></tr></table>")

    def test_a_reader_declared_wrong_raises_as_one(self) -> None:
        @dataclasses.dataclass(frozen=True, kw_only=True)
        class Wrong(fr.Html):
            @typing.override
            def value(self, cell: Element, column: Column, read: fx.ReadContext) -> str:
                msg = "declared wrong"
                raise LayoutError(msg)

        with pytest.raises(LayoutError, match=r"^declared wrong$"):
            fr.Reader(html.Holding, Wrong()).rows(html.page(html.ROW))

    def test_an_unknown_way_of_reading_a_cell_is_refused_when_built(self) -> None:
        with pytest.raises(LayoutError, match="as text or as a value"):
            fr.Html(unread_cells="number")  # ty: ignore[invalid-argument-type] (the refused value)


class TestHtmlRecords:
    """HtmlRecords' records as fr.HtmlRecords, on its tests' pages."""

    _MEETINGS = fr.Reader(
        html.Meeting,
        fr.HtmlRecords(record="div.meeting", heading="h4", heading_pattern=re.compile(r"(?P<year>\d{4}) meetings")),
    )
    _UNHEADED = r"record 1 sits under no heading matching '(?P<year>\\d{4}) meetings'"

    @pytest.mark.parametrize(
        ("body", "outcome"),
        [
            (
                html.meetings(
                    "<h4>2026 meetings</h4>",
                    html.meeting("January"),
                    "<section><h4>2025 meetings</h4>",
                    html.meeting("March"),
                    html.meeting("May"),
                    "</section>",
                ),
                [
                    html.Meeting(2026, "January", None),
                    html.Meeting(2025, "March", None),
                    html.Meeting(2025, "May", None),
                ],
            ),
            (b" ", (EmptyBodyError, "the body is empty")),
            (b"<h4>2026 meetings</h4>", (EmptyBodyError, "the page holds none of the file's records")),
            (html.meetings(html.meeting("May")), (ReadError, _UNHEADED)),
            (html.meetings("<h4>Search</h4>", html.meeting("May")), (ReadError, _UNHEADED)),
            (
                html.meetings("<h4>2026 meetings</h4>", html.meeting("May"), "<h4>2025 meetings</h4>"),
                (ReadError, "the headings ['2025 meetings'] head no record"),
            ),
            (
                html.meetings("<h4>2026 meetings</h4>", '<div class="meeting"></div>'),
                (ReadError, "record 1 holds 0 elements '.month' finds, not one"),
            ),
            (
                html.meetings(
                    "<h4>2026 meetings</h4>",
                    '<div class="meeting"><div class="month">May</div><a href="/a">a</a><a href="/b">b</a></div>',
                ),
                (ReadError, "record 1: its cell holds 2 links, not one: 'Mayab'"),
            ),
            (
                html.meetings("<h4>2026 meetings</h4>", html.meeting("May"), "<h4>2026 meetings</h4>"),
                (ReadError, "the headings ['2026 meetings'] head no record"),
            ),
        ],
        ids=[
            "headed",
            "empty",
            "no record",
            "no heading",
            "another heading",
            "heads none",
            "no cell",
            "two links",
            "twin",
        ],
    )
    def test_records_read_under_their_headings_or_raise(self, body: bytes, outcome: object) -> None:
        try:
            got: object = self._MEETINGS.rows(body)
        except ReadError as e:
            got = (type(e), str(e))
        assert got == outcome

    def test_a_record_reads_its_own_link(self) -> None:
        reader = fr.Reader(
            html.Meeting,
            fr.HtmlRecords(record="a.meeting", heading="h4", heading_pattern=re.compile(r"(?P<year>\d{4}) meetings")),
        )
        body = html.meetings("<h4>2026 meetings</h4>", html.meeting("June", "/june.htm"))
        assert reader.rows(body) == [html.Meeting(2026, "June", "/june.htm")]

    def test_records_without_headings_and_an_optional_element(self) -> None:
        class Month(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label(".month")]
            pdf: Annotated[str | None, Label('a[href$=".pdf" i]'), Link()]

        body = html.meetings(
            html.meeting("July"),
            '<div class="meeting"><div class="month">May</div><a href="/m.PDF">p</a></div>',
        )
        reader = fr.Reader(Month, fr.HtmlRecords(record="div.meeting"))
        assert reader.rows(body) == [Month("July", None), Month("May", "/m.PDF")]

    def test_a_format_leaves_records_out_and_reads_its_own_way(self) -> None:
        @dataclasses.dataclass(frozen=True, kw_only=True)
        class NoMay(fr.HtmlRecords):
            @typing.override
            def is_record(self, element: Element) -> bool:
                return fx.cell_text(element) != "May"

            @typing.override
            def value(self, cell: Element, column: Column, read: fx.ReadContext) -> str:
                return super().value(cell, column, read).upper()

        stage = NoMay(record="div.meeting", heading="h4", heading_pattern=re.compile(r"(?P<year>\d{4}) meetings"))
        body = html.meetings("<h4>2026 meetings</h4>", html.meeting("May"), html.meeting("June"))
        assert fr.Reader(html.Meeting, stage).rows(body) == [html.Meeting(2026, "JUNE", None)]

    def test_an_optional_group_states_no_value(self) -> None:
        class Maybe(msgspec.Struct, frozen=True, gc=False):
            year: int | None
            month: Annotated[str, Label(".month")]

        stage = fr.HtmlRecords(
            record="div.meeting", heading="h4", heading_pattern=re.compile(r"(?:(?P<year>\d{4}) )?meetings")
        )
        body = html.meetings("<h4>meetings</h4>", html.meeting("May"), "<h4>2026 meetings</h4>", html.meeting("June"))
        assert fr.Reader(Maybe, stage).rows(body) == [Maybe(None, "May"), Maybe(2026, "June")]

    def test_fields_sharing_the_record_each_read_it_their_own_way(self) -> None:
        class Anchor(msgspec.Struct, frozen=True, gc=False):
            text: Annotated[str, Label("")]
            link: Annotated[str, Label(""), Link()]

        reader = fr.Reader(Anchor, fr.HtmlRecords(record="a"))
        assert reader.rows(b'<a href="/x">X <b>y</b></a>') == [Anchor("X y", "/x")]

    def test_a_reader_that_takes_no_rows_reads_no_record_as_none(self) -> None:
        stage = fr.HtmlRecords(
            record="div.meeting", heading="h4", heading_pattern=re.compile(r"(?P<year>\d{4}) meetings")
        )
        reader = fr.Reader(html.Meeting, stage, empty=True)
        assert reader.rows(b"<p>none</p>") == []

    def test_a_stage_read_with_no_struct_reads_each_cell_as_its_text(self) -> None:
        columns = {"title": Column("title", "File", str, None, None, None)}
        body = b'<table><tr><th>File</th></tr><tr><td><a href="/a">A</a></td></tr></table>'
        grid = fr.Html().grid(io.BytesIO(body), fx.ReadContext(body, columns=columns))
        assert grid.text.rows() == [("A",)]


class TestACsvCellIsReadExactly:
    """A CSV writes each cell exactly: no number trimmed, no text of spaces made none."""

    class Row(msgspec.Struct, frozen=True):
        n: Annotated[int | None, Label("n")]
        x: Annotated[float | None, Label("x")]
        name: Annotated[str | None, Label("name")]

    @pytest.mark.parametrize(
        ("body", "outcome"),
        [
            (b"n,x,name\n5,1.5,a\n", [Row(5, 1.5, "a")]),
            (b"n,x,name\n 5,1.5,a\n", ReadError("the 'n' cell ' 5' is not a whole number: row 2")),
            (b"n,x,name\n5 ,1.5,a\n", ReadError("the 'n' cell '5 ' is not a whole number: row 2")),
            (b"n,x,name\n5,\t1.5,a\n", ReadError(r"the 'x' cell '\t1.5' is not a number: row 2")),
            (b'n,x,name\n 5,1.5,"a"\n', ReadError("the 'n' cell ' 5' is not a whole number: row 2")),
            (b'n,x,name\n" 5",1.5,"a"\n', ReadError("the 'n' cell ' 5' is not a whole number: row 2")),
            (b'n,x,name\n5,1.5," a, b"\n', [Row(5, 1.5, " a, b")]),
            (
                b"n,x,name\n5,1e-400,a\n",
                ReadError("the 'x' cell '1e-400' is not a number a float holds: it underflows to 0.0: row 2"),
            ),
            (b"n,x,name\n5,0e-400,a\n", [Row(5, 0.0, "a")]),
            (b"n,x,name\n5,1.5, \n", [Row(5, 1.5, " ")]),
            (b"n,x,name\n5,1.5, a \n", [Row(5, 1.5, " a ")]),
            (b"n,x,name\n ,  ,a\n", [Row(None, None, "a")]),
            (b"\xef\xbb\xbfn,x,name\n5,1.5,a\n", [Row(5, 1.5, "a")]),
            (
                b"\xef\xbb\xbf\xef\xbb\xbfn,x,name\n5,1.5,a\n",
                EncodingError("the body opens with two byte order marks: the second, U+FEFF, is the first cell's text"),
            ),
            (b'n,x,name\n"5",1.5,"a\nb"\n 6,2,c\n', ReadError("the 'n' cell ' 6' is not a whole number: row 4")),
        ],
    )
    def test_a_cell_reads_as_written_or_raises(self, body: bytes, outcome: object) -> None:
        _hold(body, outcome, fr.Reader(self.Row, fr.Csv()).rows)

    def test_a_padded_number_is_refused_by_its_cell_and_padded_reads_it(self) -> None:
        body = b"n,x,name\n5,1.5,a\n 6,2.5,b\n"
        with pytest.raises(ReadError, match=r"the 'n' cell ' 6' is not a whole number: row 3"):
            fr.Reader(self.Row, fr.Csv()).rows(body)
        assert fr.Reader(self.Row, fr.Csv(), cells=[fr.Padded()]).rows(body)[1] == self.Row(6, 2.5, "b")

    def test_an_underflowing_float_is_refused_in_every_format(self) -> None:
        with pytest.raises(ReadError, match=r"'1e-400' is not a number a float holds: it underflows to 0.0: row 2"):
            fr.Reader(self.Row, fr.Csv(), cells=[fr.Padded()]).rows(b"n,x,name\n5,1e-400,a\n")

    def test_a_second_byte_order_mark_is_refused(self) -> None:
        with pytest.raises(EncodingError, match="two byte order marks"):
            fr.Reader(self.Row, fr.Csv()).rows(b"\xef\xbb\xbf\xef\xbb\xbfn,x,name\n5,1.5,a\n")


def _hold(body: bytes, outcome: object, *reads: typing.Callable[[bytes], typing.Any]) -> None:
    """Hold each of *reads* of *body* to *outcome*: the error it raises, the frame it reads, or the rows it reads.

    An error is held to its type and its message, a frame to its dtypes and its values, and rows to their repr: NaN is
    no NaN's equal, but its repr is.
    """
    for read in reads:
        if isinstance(outcome, ReadError):
            with pytest.raises(ReadError) as caught:
                read(body)
            assert (type(caught.value), str(caught.value)) == (type(outcome), str(outcome))
        elif isinstance(outcome, pl.DataFrame):
            frame = read(body)
            assert frame.schema == outcome.schema
            assert frame.to_dicts() == outcome.to_dicts()
        else:
            assert repr(read(body)) == repr(outcome)


class _Volume(msgspec.Struct, frozen=True):
    symbol: Annotated[str, Label("Symbol")]
    volume: Annotated[int, Label("Volume")]


class TestAClosingSeparator:
    """A separator closing a line past its last cell: every line's (``"always"``) or some lines' (``"sometimes"``)."""

    @pytest.mark.parametrize(
        ("closing", "body", "outcome"),
        [
            ("always", b"Symbol|Volume|\nA|1|\nB|2|\n", [_Volume("A", 1), _Volume("B", 2)]),
            ("always", b"Symbol|Volume|\r\nA|1|\r\nB|2|\r\n", [_Volume("A", 1), _Volume("B", 2)]),
            ("always", b"Symbol|Volume|\nA|1|\nB|2|", [_Volume("A", 1), _Volume("B", 2)]),
            (
                "always",
                b"Symbol|Volume|\nA|1|\nB|2\n",
                RaggedRowError("line 3 does not end with its closing separator '|'"),
            ),
            ("always", b"Symbol|Volume\nA|1|\n", RaggedRowError("line 1 does not end with its closing separator '|'")),
            (
                "always",
                b"Symbol|Volume|\nA|1|x\n",
                RaggedRowError("line 2 does not end with its closing separator '|'"),
            ),
            (
                "always",
                b"Symbol|Volume|\nA|1|\n\nB|2|\n",
                RaggedRowError("line 3 does not end with its closing separator '|'"),
            ),
            (
                "always",
                b"Symbol||Volume|\nA||1|\n",
                UnknownLayoutError("the header ['Symbol', '', 'Volume'] is not ['Symbol', 'Volume']"),
            ),
            ("sometimes", b"Symbol|Volume\nA|1|\nB|2\n", [_Volume("A", 1), _Volume("B", 2)]),
            ("sometimes", b"Symbol|Volume|\nA|1\n", [_Volume("A", 1)]),
            ("sometimes", b"Symbol|Volume\nA|\n", RaggedRowError("row 2 has 1 field, not the header's 2")),
        ],
    )
    def test_each_line_closes_as_the_setting_says_or_the_body_raises(
        self, closing: Literal["always", "sometimes"], body: bytes, outcome: object
    ) -> None:
        _hold(body, outcome, fr.Reader(_Volume, fr.Csv(separator="|", quote=None, closing=closing)).rows)

    def test_a_line_without_it_is_named(self) -> None:
        reader = fr.Reader(_Volume, fr.Csv(separator="|", quote=None, closing="always"))
        with pytest.raises(RaggedRowError, match=r"line 3 does not end with its closing separator '\|'") as caught:
            reader.rows(b"Symbol|Volume|\nA|1|\nB|2\n")
        assert caught.value.row == 3

    class Note(msgspec.Struct, frozen=True, gc=False):
        a: Annotated[str, Label("A")]
        b: Annotated[str, Label("B")]

    @pytest.mark.parametrize(
        ("closing", "body", "outcome"),
        [
            ("sometimes", b'A,B\n1,"x,\ny"\n2,z,\n', [Note("1", "x,\ny"), Note("2", "z")]),
            ("sometimes", b'A,B\n1,"ends in a comma,"\n', [Note("1", "ends in a comma,")]),
            ("sometimes", b'A,B,\n1,"x",\n2,"y,"\n', [Note("1", "x"), Note("2", "y,")]),
            ("always", b'A,B,\n1,"x",\r\n2,"y,",\n', [Note("1", "x"), Note("2", "y,")]),
            ("always", b'A,B,\n1,"x,\ny",\n', RaggedRowError("line 2 does not end with its closing separator ','")),
            ("always", b'A,B,\n1,"x,\n', TruncatedFileError("row 2: unexpected end of data")),
        ],
        ids=["a cell over lines", "a cell ending in one", "past a quoted cell", "always", "always, over lines", "cut"],
    )
    def test_a_quoted_cell_keeps_its_separators_whatever_closes_its_line(
        self, closing: Literal["always", "sometimes"], body: bytes, outcome: object
    ) -> None:
        _hold(body, outcome, fr.Reader(self.Note, fr.Csv(closing=closing)).rows)


class TestACsvsBlankLines:
    """``Csv(blank_rows=...)``: a blank line inside a table refused, dropped or kept, as ``Sheet``'s empty row is."""

    class Symbol(msgspec.Struct, frozen=True, gc=False):
        row: Annotated[int, fr.Numbered(of="file")]
        symbol: Annotated[str | None, Label("Symbol")]

    class Pair(msgspec.Struct, frozen=True, gc=False):
        symbol: Annotated[str, Label("Symbol")]
        n: Annotated[int | None, Label("N")]

    @pytest.mark.parametrize(
        ("blank_rows", "outcome"),
        [
            ("refuse", ReadError("row 3 is empty, and a table's rows run to its end")),
            ("drop", [Symbol(2, "AAA"), Symbol(4, "BBB")]),
            ("keep", [Symbol(2, "AAA"), Symbol(3, None), Symbol(4, "BBB")]),
        ],
        ids=["refuse", "drop", "keep"],
    )
    def test_a_one_column_file_s_blank_line_is_refused_dropped_or_kept(
        self, blank_rows: Literal["refuse", "drop", "keep"], outcome: object
    ) -> None:
        reader = fr.Reader(self.Symbol, fr.Csv(blank_rows=blank_rows))
        _hold(b"Symbol\nAAA\n\nBBB\n", outcome, reader.rows)
        _hold(b"Symbol\r\nAAA\r\n\r\nBBB\r\n", outcome, reader.rows)

    @pytest.mark.parametrize(("parser", "spaces"), [(fr.Csv, "   "), (fr.Text, None)], ids=["Csv", "Text"])
    def test_a_line_of_spaces_is_no_blank_line_but_a_row(
        self, parser: type[fr.Csv | fr.Text], spaces: str | None
    ) -> None:
        # A blank line is an empty one, but a Report's: a CSV's line of spaces is its text, a Text's a cell of none.
        for blank_rows in ("refuse", "drop", "keep"):
            rows = fr.Reader(self.Symbol, parser(blank_rows=blank_rows)).rows(b"Symbol\nAAA\n   \nBBB\n")
            assert rows == [self.Symbol(2, "AAA"), self.Symbol(3, spaces), self.Symbol(4, "BBB")]

    @pytest.mark.parametrize(
        ("blank_rows", "outcome"),
        [
            ("refuse", ReadError("row 4 is empty, and a table's rows run to its end")),
            ("drop", [Pair("AAA", 1), Pair("BBB", 2)]),
            (
                "keep",
                ReadError(
                    "the ['Symbol'] columns have an empty cell, a short row or no column, and every cell"
                    " holds a value: row 4"
                ),
            ),
        ],
        ids=["refuse", "drop", "keep"],
    )
    def test_a_wider_file_s_blank_line_is_no_ragged_row(
        self, blank_rows: Literal["refuse", "drop", "keep"], outcome: object
    ) -> None:
        _hold(b"Symbol,N\nAAA,1\nBBB,2\n\n", outcome, fr.Reader(self.Pair, fr.Csv(blank_rows=blank_rows)).rows)

    def test_a_refused_blank_line_is_named_by_its_line(self) -> None:
        with pytest.raises(ReadError) as caught:
            fr.Reader(self.Symbol, fr.Csv()).rows(b'Symbol\n"A\nB"\n\nC\n')
        assert (type(caught.value), str(caught.value), caught.value.row) == (
            ReadError,
            "row 4 is empty, and a table's rows run to its end",
            4,
        )

    @pytest.mark.parametrize(
        ("table", "body"),
        [
            (fr.Header(header_row=2), b"Prices\nSymbol\nAAA\n\nBBB\n"),
            (fr.Headerless(skip=1), b"Symbol\nAAA\n\nBBB\n"),
            (fr.Preamble(), b"Prices\n\nSymbol\nAAA\n\nBBB\n"),
            (fr.Titled([re.compile("Prices"), re.compile("")]), b"Prices\n\nSymbol\nAAA\n\nBBB\n"),
            (fr.Trailer(re.compile("END")), b"Symbol\nAAA\n\nBBB\nEND\n"),
            (fr.Sectioned(re.compile("Symbol"), at=1, count=2), b"Symbol\nZZZ\nSymbol\nAAA\n\nBBB\n"),
        ],
        ids=["Header", "Headerless", "Preamble", "Titled", "Trailer", "Sectioned"],
    )
    def test_every_finder_reading_a_table_to_its_end_holds_its_rule(self, table: fx.TableFinder, body: bytes) -> None:
        def symbols(blank_rows: Literal["refuse", "drop", "keep"]) -> list[str | None]:
            reader = fr.Reader(self.Symbol, fr.Csv(blank_rows=blank_rows), table=table)
            return [row.symbol for row in reader.rows(body)]

        with pytest.raises(ReadError, match=r"^row \d is empty, and a table's rows run to its end$"):
            symbols("refuse")
        assert (symbols("drop"), symbols("keep")) == (["AAA", "BBB"], ["AAA", None, "BBB"])

    @pytest.mark.parametrize("table", [fr.Cut(), fr.Found(key="symbol")], ids=["Cut", "Found"])
    def test_a_cut_and_a_found_table_drop_it_and_take_no_other_rule(self, table: fx.TableFinder) -> None:
        reader = fr.Reader(self.Symbol, fr.Csv(), table=table)
        assert reader.rows(b"Symbol\nAAA\n\nBBB\n") == [self.Symbol(2, "AAA"), self.Symbol(4, "BBB")]
        for blank_rows in ("drop", "keep"):
            with pytest.raises(
                LayoutError,
                match=rf"^a \w+ drops a table's empty rows itself, so it reads no format's blank_rows='{blank_rows}'$",
            ):
                fr.Reader(self.Symbol, fr.Csv(blank_rows=blank_rows), table=table)

    @pytest.mark.parametrize(
        ("table", "parser", "finder"),
        [
            (fr.Noted(), fr.Csv(blank_rows="keep"), r"a Noted table ends at its first empty row"),
            (fr.Noted(ends="undated"), fr.Sheet(blank_rows="keep"), r"a Noted table ends at its first empty row"),
            (fr.Beside(table=fr.Noted()), fr.Sheet(blank_rows="keep"), r"a Noted table ends at its first empty row"),
            (fr.Cut(), fr.Sheet(blank_rows="keep"), r"a Cut drops a table's empty rows itself"),
            (fr.Found(key="symbol"), fr.Sheet(blank_rows="keep"), r"a Found drops a table's empty rows itself"),
            (fr.Cut(), fr.Text(blank_rows="keep"), r"a Cut drops a table's empty rows itself"),
        ],
        ids=["Noted", "Noted, a sheet", "Beside over Noted", "Cut, a sheet", "Found, a sheet", "Cut, a text"],
    )
    def test_a_finder_that_decides_its_blank_rows_refuses_a_format_s_rule_when_built(
        self, table: fx.TableFinder, parser: fx.Parser, finder: str
    ) -> None:
        with pytest.raises(LayoutError, match=rf"^{finder}, so it reads no format's blank_rows='keep'$"):
            fr.Reader(self.Symbol, parser, table=table)

    class Spanned(msgspec.Struct, frozen=True, gc=False):
        row: Annotated[int, fr.Numbered(of="file")]
        symbol: Annotated[str | None, Label("Symbol"), Span(0, 6)]

    @pytest.mark.parametrize(
        ("row", "parser", "body"),
        [
            (Symbol, fr.Text, b"Symbol\nAAA\n\nBBB\n"),
            (Spanned, fr.Fixed, b"Symbol\nAAA   \n\nBBB   \n"),
        ],
        ids=["Text", "Fixed"],
    )
    def test_a_text_s_and_a_fixed_width_file_s_blank_line_is_a_csv_s(
        self, row: type[msgspec.Struct], parser: type[fr.Text | fr.Fixed], body: bytes
    ) -> None:
        def symbols(blank_rows: Literal["refuse", "drop", "keep"]) -> list[str | None]:
            rows = fr.Reader(row, parser(blank_rows=blank_rows)).rows(body)
            return [typing.cast("typing.Any", read).symbol for read in rows]

        with pytest.raises(ReadError, match=r"^row 3 is empty, and a table's rows run to its end$") as caught:
            symbols("refuse")
        assert (type(caught.value), caught.value.row) == (ReadError, 3)
        assert (symbols("drop"), symbols("keep")) == (["AAA", "BBB"], ["AAA", None, "BBB"])

    def test_a_rule_of_another_word_is_refused_when_built(self) -> None:
        skip: typing.Any = "skip"
        with pytest.raises(
            LayoutError, match=r"^the Csv's blank_rows is 'skip', not one of \['refuse', 'drop', 'keep'\]$"
        ):
            fr.Reader(self.Symbol, fr.Csv(blank_rows=skip))


class _Spanned(msgspec.Struct, frozen=True):
    symbol: Annotated[str, Label("SYM"), Span(0, 4)]
    count: Annotated[int, Label("COUNT"), Span(5, 10)]
    rate: Annotated[float | None, Label("RATE"), Span(10, 15)]
    day: Annotated[dt.date, Label("DAY"), Format("%Y%m%d"), Span(15, 23)]
    open: Annotated[bool, Label("O"), Flag(true="Y", false="N"), Span(23, 24)]


_FIXED = fr.Reader(_Spanned, fr.Fixed())
_SPANNED_HEADER = b"SYM  COUNTRATE DAY     O\n"
_SPANNED_ROWS = b"AB   00012 1.5 20261106Y\nABCD     7     20261109N\n"


def test_a_fixed_width_file_reads_each_cell_at_its_span_stripped_of_its_spaces() -> None:
    assert _FIXED.rows(_SPANNED_HEADER + _SPANNED_ROWS) == [
        _Spanned("AB", 12, 1.5, dt.date(2026, 11, 6), open=True),
        _Spanned("ABCD", 7, None, dt.date(2026, 11, 9), open=False),
    ]


def test_a_fixed_width_file_without_a_header_reads_every_line_as_a_row() -> None:
    reader = fr.Reader(_Spanned, fr.Fixed(), table=fr.Headerless())
    assert reader.rows(_SPANNED_ROWS)[1] == _Spanned("ABCD", 7, None, dt.date(2026, 11, 9), open=False)


def test_a_fixed_width_file_s_columns_may_touch() -> None:
    class Volume(msgspec.Struct, frozen=True):
        series: Annotated[int, Span(0, 9)]
        volume: Annotated[int, Span(9, 18)]

    reader = fr.Reader(Volume, fr.Fixed(), table=fr.Headerless())
    assert reader.rows(b"000000006000000000\r\n") == [Volume(6, 0)]


_SPANNED_SCHEMA = {"symbol": pl.String, "count": pl.Int64, "rate": pl.Float64, "day": pl.Date, "open": pl.Boolean}
#: What a headerless reader raises: it reads the header line as row 1, whose 'COUNT' is no number.
_HEADER_AS_A_ROW = ReadError("the 'COUNT' cell 'COUNT' is not a whole number: row 1")


@pytest.mark.parametrize(
    ("body", "headed", "headerless"),
    [
        (
            _SPANNED_HEADER + _SPANNED_ROWS,
            pl.DataFrame(
                {
                    "symbol": ["AB", "ABCD"],
                    "count": [12, 7],
                    "rate": [1.5, None],
                    "day": [dt.date(2026, 11, 6), dt.date(2026, 11, 9)],
                    "open": [True, False],
                },
                schema=_SPANNED_SCHEMA,
            ),
            _HEADER_AS_A_ROW,
        ),
        (
            _SPANNED_HEADER + b"ABCD 12345-2.0520261106Y\r\n",
            pl.DataFrame(
                {"symbol": ["ABCD"], "count": [12345], "rate": [-2.05], "day": [dt.date(2026, 11, 6)], "open": [True]},
                schema=_SPANNED_SCHEMA,
            ),
            _HEADER_AS_A_ROW,
        ),
        (
            _SPANNED_HEADER + b"AB   00012 1.5 20261106Y \n",
            RaggedRowError("row 2 has 0 fields, not the header's 5"),
            RaggedRowError("row 2 has 0 fields, not the file's 5"),
        ),
        (
            _SPANNED_HEADER + b"AB  x00012 1.5 20261106Y\n",
            RaggedRowError("row 2 has 0 fields, not the header's 5"),
            RaggedRowError("row 2 has 0 fields, not the file's 5"),
        ),
        (
            _SPANNED_HEADER + b"AB   0001x 1.5 20261106Y\n",
            ReadError("the 'COUNT' cell '0001x' is not a whole number: row 2"),
            _HEADER_AS_A_ROW,
        ),
        (
            _SPANNED_HEADER + b"     00012 1.5 20261106Y\n",
            ReadError(
                "the ['SYM'] columns have an empty cell, a short row or no column, and every cell holds a value: row 2"
            ),
            _HEADER_AS_A_ROW,
        ),
        (
            b"SYM  COUNTRATE DAY      \n" + _SPANNED_ROWS,
            UnknownLayoutError(
                "the header ['SYM', 'COUNT', 'RATE', 'DAY', ''] is not ['SYM', 'COUNT', 'RATE', 'DAY', 'O']"
            ),
            _HEADER_AS_A_ROW,
        ),
        (
            b"SYM COUNTRATE DAY     O\n" + _SPANNED_ROWS,
            RaggedRowError("row 1 'SYM COUNTRATE DAY     O' is not laid out as the header"),
            RaggedRowError("row 1 has 0 fields, not the file's 5"),
        ),
        (_SPANNED_HEADER, EmptyBodyError("the body is a header and no rows"), _HEADER_AS_A_ROW),
    ],
)
def test_a_fixed_width_file_reads_or_raises_with_a_header_and_without(
    body: bytes, headed: object, headerless: object
) -> None:
    _hold(body, headed, _FIXED.frame)
    _hold(body, headerless, fr.Reader(_Spanned, fr.Fixed(), table=fr.Headerless()).frame)


@pytest.mark.parametrize(
    ("body", "error", "words"),
    [
        (_SPANNED_HEADER + b"AB   00012 1.5 20261106Y \n", RaggedRowError, "row 2 has 0 fields"),
        (_SPANNED_HEADER + b"AB   1 1.5 20261106Y\n", RaggedRowError, "row 2 has 0 fields"),
        (_SPANNED_HEADER + b"AB  x00012 1.5 20261106Y\n", RaggedRowError, "row 2 has 0 fields"),
        (_SPANNED_HEADER + _SPANNED_ROWS + b"\n", ReadError, r"^row 4 is empty, and a table's rows run to its end$"),
        (b"SYM COUNTRATE DAY     O\n" + _SPANNED_ROWS, RaggedRowError, "row 1 .* is not laid out as the header"),
        (b"SYM  COUNTRATE DAY      \n" + _SPANNED_ROWS, UnknownLayoutError, r"the header \['SYM'.*''\] is not"),
        (_SPANNED_HEADER + b"AB   0001x 1.5 20261106Y\n", ReadError, "the 'COUNT' cell '0001x' is not a whole number"),
        (_SPANNED_HEADER + b"AB   00012 1.5 20261131Y\n", ReadError, "the 'DAY' cell '20261131' is not a date"),
        (_SPANNED_HEADER + b"AB   \t0012 1.5 20261106Y\n", ReadError, r"the 'COUNT' cell '\\t0012' is not a whole"),
        (_SPANNED_HEADER, EmptyBodyError, "a header and no rows"),
        (b"  \n", EmptyBodyError, "the body is empty"),
        (_SPANNED_HEADER + b"AB   00012 1.5 20261106\xff\n", EncodingError, "not UTF-8"),
    ],
)
def test_a_fixed_width_file_that_is_not_its_table_raises(body: bytes, error: type[ReadError], words: str) -> None:
    with pytest.raises(error, match=words):
        _FIXED.frame(body)


class _OneSpan(msgspec.Struct, frozen=True):
    code: Annotated[str, Label("CODE"), Span(0, 4)]


@pytest.mark.parametrize("table", [fr.Header(), fr.Headerless()])
@pytest.mark.parametrize("line", [b"ABCDE", b"AB"])
def test_a_line_of_another_length_is_no_row_of_a_one_span_table(table: fr.Header | fr.Headerless, line: bytes) -> None:
    header = b"CODE\n" if isinstance(table, fr.Header) else b""
    reader = fr.Reader(_OneSpan, fr.Fixed(), table=table)
    row = 3 if header else 2
    with pytest.raises(RaggedRowError, match=f"row {row} has 0 fields") as raised:
        reader.frame(header + b"ABCD\n" + line + b"\n")
    assert raised.value.row == row


def test_a_fixed_width_line_padded_with_nuls_holds_them_as_its_text() -> None:
    reader = fr.Reader(_OneSpan, fr.Fixed(), table=fr.Headerless())
    assert reader.rows(b"AB\x00\x00\nABCD\n") == [_OneSpan("AB\x00\x00"), _OneSpan("ABCD")]


@pytest.mark.parametrize("header", [b"CODE \n", b"COD\n"])
@pytest.mark.parametrize("rows", [b"", b"ABCD\n"])
def test_a_one_span_header_of_another_length_raises(header: bytes, rows: bytes) -> None:
    with pytest.raises(RaggedRowError, match=r"row 1 .* is not laid out as the header"):
        fr.Reader(_OneSpan, fr.Fixed()).frame(header + rows)


def test_a_fixed_width_file_s_headerless_fields_are_the_spanned_ones_in_order() -> None:
    fields = ["count", "symbol", "rate", "day", "open"]
    for table in (
        fr.Headerless(fields=fields),
        fr.Given({}, table=fr.Headerless(fields=fields)),  # and under each finder that hands one on
        fr.Sectioned(re.compile("ABC"), table=fr.Headerless(fields=fields)),
        fr.Trailer(re.compile("END"), table=fr.Headerless(fields=fields)),
    ):
        with pytest.raises(LayoutError, match=r"the Headerless fields .* are not the spanned fields"):
            fr.Reader(_Spanned, fr.Fixed(), table=table)
    reader = fr.Reader(_Spanned, fr.Fixed(), table=fr.Headerless(fields=["symbol", "count", "rate", "day", "open"]))
    assert reader.rows(_SPANNED_ROWS)[0].count == 12


def test_a_fixed_width_file_s_final_line_ending_is_checked() -> None:
    reader = fr.Reader(_Spanned, fr.Fixed(final_line_ending=True))
    with pytest.raises(TruncatedFileError, match="it was cut"):
        reader.frame(_SPANNED_HEADER + b"AB   00012 1.5 20261106Y")


def test_a_fixed_width_cell_that_is_a_null_word_once_stripped_holds_no_value() -> None:
    reader = fr.Reader(_Spanned, fr.Fixed(), null_values=["-99"])
    assert reader.rows(_SPANNED_HEADER + b"AB   00012 -99 20261106Y\n")[0].rate is None


def test_a_trailer_states_a_field_beside_a_fixed_width_file_s_spans() -> None:
    class Stamped(msgspec.Struct, frozen=True):
        symbol: Annotated[str, Span(0, 6)]
        count: Annotated[int, Span(6, 12)]
        stamp: Annotated[dt.date, Format("%Y%m%d")]

    reader = fr.Reader(Stamped, fr.Fixed(), table=fr.Trailer(re.compile(r"END (?P<stamp>\d{8}) (?P<count>\d+)")))
    body = b"symbolcount \nACME  000012\nEND 20261116 1\n"
    assert reader.rows(body) == [Stamped("ACME", 12, dt.date(2026, 11, 16))]


def test_a_title_above_a_one_span_table_is_read_by_its_text() -> None:
    class Dated(msgspec.Struct, frozen=True):
        as_of: Annotated[dt.date, Format("%m%d%Y")]
        code: Annotated[str, Label("CODE"), Span(0, 4)]

    reader = fr.Reader(Dated, fr.Fixed(), table=fr.Titled([re.compile(r" *(?P<as_of>\d{8})")]))
    assert reader.rows(b"  11062026\nCODE\nAB  \n") == [Dated(dt.date(2026, 11, 6), "AB")]


def test_a_fixed_width_layout_out_of_place_is_refused_when_built() -> None:
    class Unspanned(msgspec.Struct, frozen=True):
        a: Annotated[str, Span(0, 2)]
        b: str

    class Overlapping(msgspec.Struct, frozen=True):
        a: Annotated[str, Span(0, 4)]
        b: Annotated[str, Span(3, 6)]

    class Empty(msgspec.Struct, frozen=True):
        a: Annotated[str, Span(2, 2)]

    trailer = fr.Trailer(re.compile(r"(?P<a>\w+)"))
    for row, table, words in [
        (Unspanned, None, "the field 'b' needs a Span"),
        (Overlapping, trailer, "the field 'a' needs a Span, .* a stated field takes none"),
        (Overlapping, None, "not one or more, in order"),
        (Empty, None, "not one or more, in order"),
    ]:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(row, fr.Fixed(), table=table)


def test_a_span_is_refused_when_built_under_any_format_but_fixed() -> None:
    with pytest.raises(LayoutError, match=r"the fields \['symbol', .*\] name a Span, .* which only Fixed reads"):
        fr.Reader(_Spanned, fr.Csv())


class TestAJoinedField:
    """A date written across two columns (``Joined``), its two cells read as one text by its Format."""

    class Indexed(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        month: Annotated[dt.date | None, Label("Index Month"), Joined("Index Year"), Format("%B %Y")]
        value: Annotated[float | None, Label("Value")] = None

    class Quarterly(msgspec.Struct, frozen=True, gc=False):
        quarter: Annotated[dt.date, Label("YEAR"), Joined("QUARTER", separator=":"), Format("%Y:%q")]
        value: Annotated[float, Label("V")]

    def test_a_csv_s_two_cells_are_one_date_and_two_empty_ones_none(self) -> None:
        body = b"Name,Index Month,Index Year,Value\na,January,2022,1.5\nb,,,2\n"
        assert fr.Reader(self.Indexed, fr.Csv()).rows(body) == [
            self.Indexed("a", dt.date(2022, 1, 1), 1.5),
            self.Indexed("b", None, 2.0),
        ]

    def test_a_custom_separator_joins_the_cells(self) -> None:
        assert fr.Reader(self.Quarterly, fr.Csv()).rows(b"YEAR,QUARTER,V\n2026,3,1\n") == [
            self.Quarterly(dt.date(2026, 7, 1), 1.0)
        ]

    @pytest.mark.parametrize("row", [b"a,January,,1", b"a,,2022,1"], ids=["no second", "no first"])
    def test_one_cell_without_the_other_is_refused_by_its_row(self, row: bytes) -> None:
        with pytest.raises(
            ReadError,
            match=r"^row 2 holds one of the 'Index Month' and 'Index Year' cells, which write one value together: both",
        ) as caught:
            fr.Reader(self.Indexed, fr.Csv()).rows(b"Name,Index Month,Index Year,Value\n" + row + b"\n")
        assert (caught.value.row, caught.value.label) == (2, "Index Month")

    def test_a_required_joined_field_s_two_empty_cells_are_an_empty_cell(self) -> None:
        with pytest.raises(ReadError, match=r"^the \['YEAR'\] columns have an empty cell"):
            fr.Reader(self.Quarterly, fr.Csv()).rows(b"YEAR,QUARTER,V\n,,1\n")

    def test_a_sheet_reads_each_cell_as_its_text_a_number_year_too(self) -> None:
        header = ["Name", "Index Month", "Index Year", "Value"]
        body = workbook({"S": [header, ["a", "March", 2022, 1.5], ["b", "May", "2023", 2]]})
        assert fr.Reader(self.Indexed, fr.Sheet()).rows(body) == [
            self.Indexed("a", dt.date(2022, 3, 1), 1.5),
            self.Indexed("b", dt.date(2023, 5, 1), 2.0),
        ]
        with pytest.raises(ReadError, match=r"^the 'Index Month' cell 'March 2022.5' is not a date written %B %Y"):
            fr.Reader(self.Indexed, fr.Sheet()).rows(workbook({"S": [header, ["a", "March", 2022.5, 1]]}))

    #: What a row holding one of the two cells raises.
    _ONE_OF_THE_TWO = ReadError(
        "row 2 holds one of the 'Index Month' and 'Index Year' cells, which write one value together: both hold it, "
        "or neither"
    )

    @pytest.mark.parametrize(
        ("body", "outcome"),
        [
            (
                b"Name,Index Month,Index Year,Value\na,January,2022,1.5\nb,,,2\n",
                [Indexed("a", dt.date(2022, 1, 1), 1.5), Indexed("b", None, 2.0)],
            ),
            (b"Name,Index Month,Index Year,Value\na,January,,1.5\n", _ONE_OF_THE_TWO),
            (b"Name,Index Month,Index Year,Value\na,,2022,1.5\n", _ONE_OF_THE_TWO),
            (
                b"Name,Index Month,Index Year,Value\na,Janvier,2022,1.5\n",
                ReadError("the 'Index Month' cell 'Janvier 2022' is not a date written %B %Y: row 2"),
            ),
            (
                b"Name,Index Month,Index Year,Value\na, ,2022,1.5\n",
                ReadError("the 'Index Month' cell '  2022' is not a date written %B %Y: row 2"),
            ),
            (
                b"Name,Index Month,Index Year\na,May,2022\n",
                UnknownLayoutError(
                    "the header ['Name', 'Index Month', 'Index Year'] is not "
                    "['Name', 'Index Month', 'Index Year', 'Value']"
                ),
            ),
        ],
    )
    def test_a_csv_reads_its_two_cells_as_one_date_or_raises(self, body: bytes, outcome: object) -> None:
        _hold(body, outcome, fr.Reader(self.Indexed, fr.Csv()).rows)

    class Dated(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str | None, Label("Name")]
        month: Annotated[dt.date | None, Label("Index Month"), Joined("Index Year"), Format("%B %Y")]

    @pytest.mark.parametrize(
        ("row", "outcome"),
        [
            (["a", "March", 2022], [Dated("a", dt.date(2022, 3, 1))]),
            (["a", "March", "2022"], [Dated("a", dt.date(2022, 3, 1))]),
            ([None, None, None], EmptyBodyError("the body is a header and no rows")),
            (["a", "March", None], _ONE_OF_THE_TWO),
            (["a", "March", True], ReadError("the 'Index Month' cell 'March true' is not a date written %B %Y: row 2")),
        ],
    )
    def test_a_sheet_reads_a_year_written_as_a_number_or_as_text_and_raises_otherwise(
        self, row: list[Cell], outcome: object
    ) -> None:
        body = workbook({"S": [["Name", "Index Month", "Index Year"], row]})
        _hold(body, outcome, fr.Reader(self.Dated, fr.Sheet()).rows)

    def test_a_header_rule_and_a_found_table_find_the_second_column_by_its_label(self) -> None:
        named = fr.Reader(self.Indexed, fr.Csv(), table=fr.Header(header=fr.Named()))
        assert named.rows(b"Index Year,Value,Index Month,Name\n2022,1,May,a\n") == [
            self.Indexed("a", dt.date(2022, 5, 1), 1.0)
        ]
        found = fr.Reader(self.Indexed, fr.Csv(), table=fr.Found(key="name"))
        assert found.rows(b"Title\nName,Index Year,Index Month\na,2022,May\n") == [
            self.Indexed("a", dt.date(2022, 5, 1))
        ]
        published = fr.Reader(self.Indexed, fr.Csv(), table=fr.Header(header=fr.Headers(lacking=((), ("month",)))))
        assert published.rows(b"Name,Value\na,1\n") == [self.Indexed("a", None, 1.0)]
        with pytest.raises(UnknownLayoutError, match="is none of the file's"):
            published.rows(b"Name,Index Year,Value\na,2022,1\n")

    def test_a_header_read_by_name_names_a_required_field_s_second_column(self) -> None:
        named = fr.Reader(self.Quarterly, fr.Csv(), table=fr.Header(header=fr.Named()))
        with pytest.raises(UnknownLayoutError, match=r"lacks \['QUARTER'\], which every one names"):
            named.rows(b"V,YEAR\n1,2026\n")

    def test_a_long_table_keeps_it_with_the_record(self) -> None:
        class Forecast(msgspec.Struct, frozen=True, gc=False):
            survey: Annotated[dt.date, Label("YEAR"), Joined("QUARTER"), Format("%Y %q")]
            horizon: int
            value: float | None

        long = fr.Long(keys=re.compile(r"RGDP(\d)"), key_text=lambda match: match[1])
        assert fr.Reader(Forecast, fr.Csv(), shape=long).rows(b"YEAR,QUARTER,RGDP1,RGDP2\n2026,1,2.5,\n") == [
            Forecast(dt.date(2026, 1, 1), 1, 2.5),
            Forecast(dt.date(2026, 1, 1), 2, None),
        ]

    @pytest.mark.parametrize(
        ("annotation", "words"),
        [
            (Annotated[dt.date, Joined("b")], "is Joined, so it is a date or time read by its Format, and has no Span"),
            (Annotated[dt.date, Joined("b"), Format("%B %Y"), Span(0, 3)], "is Joined, so it is a date or time"),
            (Annotated[dt.datetime, Joined("b")], "is Joined, so it is a date or time"),
            (Annotated[str, Joined("b")], "is Joined, so it is a date or time"),
            (Annotated[int, Joined("b"), Format("%Y")], "is no date or time, so it takes no Format"),
        ],
        ids=["no format", "a span", "a moment of no format", "text", "a number"],
    )
    @pytest.mark.parametrize("kind", [fr.Csv(), fr.Sheet()], ids=["csv", "sheet"])
    def test_a_joined_field_that_is_no_date_read_by_its_format_is_refused_when_built(
        self, annotation: object, words: str, kind: fr.Csv | fr.Sheet
    ) -> None:
        row = msgspec.defstruct("Row", [("a", annotation)], frozen=True)
        with pytest.raises(LayoutError, match=words):
            fr.Reader(row, kind)


_DAY = dt.date(2026, 1, 2)


class TestACellField:
    """A sheet's field one cell states for every row (``Cell``), read from the whole sheet by its kind."""

    class Stated(msgspec.Struct, frozen=True, gc=False):
        code: Annotated[str, At("A1")]
        as_of: Annotated[dt.date | None, At("C1")]
        name: Annotated[str, Label("Name")]
        count: Annotated[int, Label("Count")]
        size: Annotated[float | None, At("E1")] = None

    class Over(msgspec.Struct, frozen=True, gc=False):
        """A date and a time stated over the table's column of whole numbers."""

        as_of: Annotated[dt.date, At("B1")]
        at: Annotated[dt.time | None, At("B2")]
        name: Annotated[str, Label("Name")]
        count: Annotated[int, Label("Count")]

    _READER = fr.Reader(Stated, fr.Sheet(), table=fr.Header(header_row=2), null_values=["NA"])

    @staticmethod
    def _body(*over: Cell) -> bytes:
        return workbook({"S": [list(over), ["Name", "Count"], ["a", 1], ["b", 2]]})

    def test_a_date_cell_and_a_text_code_over_the_table_state_every_row(self) -> None:
        assert self._READER.rows(self._body("X1", None, _DAY)) == [
            self.Stated("X1", _DAY, "a", 1),
            self.Stated("X1", _DAY, "b", 2),
        ]

    def test_a_number_cell_is_typed_as_its_field(self) -> None:
        assert self._READER.rows(self._body("X1", None, _DAY, None, 7))[0] == self.Stated("X1", _DAY, "a", 1, 7.0)

    @pytest.mark.parametrize("cell", [None, "NA", "  "], ids=["empty", "a null word", "spaces"])
    def test_an_empty_cell_or_a_null_word_holds_none(self, cell: Cell) -> None:
        assert self._READER.rows(self._body("X1", None, cell, None, cell))[0] == self.Stated("X1", None, "a", 1)

    def test_a_required_empty_cell_raises(self) -> None:
        with pytest.raises(ReadError, match=r"^the \['code'\] columns have an empty cell"):
            self._READER.rows(self._body(None, None, _DAY))

    def test_a_cell_outside_the_sheet_is_empty(self) -> None:
        class Far(msgspec.Struct, frozen=True, gc=False):
            right: Annotated[dt.date | None, At("Z1")]
            below: Annotated[str | None, At("A99")]
            name: Annotated[str, Label("Name")]

        reader = fr.Reader(Far, fr.Sheet(), table=fr.Header(header_row=2))
        assert reader.rows(workbook({"S": [["As of"], ["Name"], ["a"]]})) == [Far(None, None, "a")]

    @pytest.mark.parametrize(
        ("over", "words"),
        [
            (["X1", None, "soon"], r"'as_of' cell 'soon' is not a date written %Y-%m-%d: row 1"),
            (["X1", None, 46000], r"'as_of' cell '46000' is not a date cell or text: row 1"),
            (["X1", None, _DAY, None, "1.5"], r"'size' cell '1\.5' is not a number cell: row 1"),
            (["X1", None, _DAY, None, True], r"'size' cell 'true' is not a number cell: row 1"),
            ([7, None, _DAY], r"'code' cell '7' is not a text cell: mark the field AsWritten\(\): row 1"),
        ],
        ids=["text for a date", "a number for a date", "text for a number", "a boolean for a number", "a number"],
    )
    def test_a_cell_of_a_kind_its_field_refuses_raises_naming_it_by_its_sheet_row(
        self, over: list[Cell], words: str
    ) -> None:
        with pytest.raises(ReadError, match=f"^the {words}$") as caught:
            self._READER.rows(self._body(*over))
        assert caught.value.row == 1

    def test_a_number_cell_is_its_text_where_the_field_is_as_written(self) -> None:
        class Coded(msgspec.Struct, frozen=True, gc=False):
            code: Annotated[str, At("A1"), AsWritten()]
            name: Annotated[str, Label("Name")]

        reader = fr.Reader(Coded, fr.Sheet(), table=fr.Header(header_row=2))
        assert reader.rows(workbook({"S": [[12345], ["Name"], ["a"]]})) == [Coded("12345", "a")]

    def test_a_date_and_a_time_over_a_column_of_numbers_are_their_cells(self) -> None:
        body = workbook({"S": [["As of", _DAY], ["At", dt.time(16)], ["Name", "Count"], ["a", 1]]})
        reader = fr.Reader(self.Over, fr.Sheet(), table=fr.Header(header_row=3))
        assert reader.rows(body) == [self.Over(_DAY, dt.time(16), "a", 1)]

    def test_a_table_beside_others_and_a_header_rule_leave_it_out(self) -> None:
        body = workbook({"S": [["X1", None, _DAY, "note"], ["Name", "Count", None, "aside"], ["a", 1, None, "x"]]})
        beside = fr.Reader(self.Stated, fr.Sheet(), table=fr.Beside(table=fr.Header(header_row=2)))
        assert beside.rows(body) == [self.Stated("X1", _DAY, "a", 1)]
        named = fr.Reader(self.Stated, fr.Sheet(), table=fr.Header(header_row=2, header=fr.Named()))
        assert named.rows(workbook({"S": [["X1", None, _DAY], ["Count", "Name"], [1, "a"]]})) == [
            self.Stated("X1", _DAY, "a", 1)
        ]
        with pytest.raises(LayoutError, match=r"the headers lack \['as_of'\], which are no fields read from a column"):
            fr.Reader(self.Stated, fr.Sheet(), table=fr.Header(header=fr.Headers(lacking=((), ("as_of",)))))

    def test_a_reader_of_one_reads_no_sheet_typed_in_one_load(self) -> None:
        assert fr.Reader(self.Stated, fr.Sheet())._typed is None

    @pytest.mark.parametrize("kind", [fr.Csv(), fr.Fixed()], ids=["csv", "fixed"])
    def test_a_format_but_a_sheet_refuses_it_when_built(self, kind: fr.Csv | fr.Fixed) -> None:
        with pytest.raises(LayoutError, match=r"^the field 'code' is a Cell's, which only a sheet's reader reads$"):
            fr.Reader(self.Stated, kind)

    @pytest.mark.parametrize("address", ["1A", "a1", "A0", "ABCD1", ""])
    def test_an_address_excel_does_not_write_is_refused_when_built(self, address: str) -> None:
        row = msgspec.defstruct("Row", [("day", Annotated[dt.date, At(address)])], frozen=True)
        with pytest.raises(LayoutError, match=f"^{re.escape(repr(address))} is no cell"):
            fr.Reader(row, fr.Sheet())

    @pytest.mark.parametrize(
        ("over", "outcome"),
        [
            (["X1", None, _DAY], [Stated("X1", _DAY, "a", 1), Stated("X1", _DAY, "b", 2)]),
            (["X1", None, None, None, 2.5], [Stated("X1", None, "a", 1, 2.5), Stated("X1", None, "b", 2, 2.5)]),
            (["X1", None, _DAY, None, "NA"], [Stated("X1", _DAY, "a", 1), Stated("X1", _DAY, "b", 2)]),
            (
                [None, None, _DAY],
                ReadError(  # its cell's row, A1's
                    "the ['code'] columns have an empty cell, a short row or no column, and every cell holds a value: "
                    "row 1"
                ),
            ),
            (["X1", None, "soon"], ReadError("the 'as_of' cell 'soon' is not a date written %Y-%m-%d: row 1")),
            (["X1", None, 46000], ReadError("the 'as_of' cell '46000' is not a date cell or text: row 1")),
            (["X1", None, _DAY, None, "1.5"], ReadError("the 'size' cell '1.5' is not a number cell: row 1")),
            (["X1", None, _DAY, None, True], ReadError("the 'size' cell 'true' is not a number cell: row 1")),
        ],
    )
    def test_the_cells_over_the_table_state_every_row_or_raise(self, over: list[Cell], outcome: object) -> None:
        _hold(self._body(*over), outcome, self._READER.rows)

    def test_a_date_and_a_time_over_numbers_state_every_row(self) -> None:
        body = workbook({"S": [["As of", _DAY], ["At", dt.time(16)], ["Name", "Count"], ["a", 1], ["b", 2]]})
        reader = fr.Reader(self.Over, fr.Sheet(), table=fr.Header(header_row=3))
        assert reader.rows(body) == [self.Over(_DAY, dt.time(16), "a", 1), self.Over(_DAY, dt.time(16), "b", 2)]


class TestANonFiniteField:
    """A float field that holds NaN and the infinities (``NonFinite``)."""

    class Ratio(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("name")]
        value: Annotated[float | None, Label("value"), NonFinite()]

    class Texted(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("name")]
        value: Annotated[float | None, Label("value"), NonFinite(), NumberText()]

    class Plain(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("name")]
        value: Annotated[float | None, Label("value")]

    _TEXTS: typing.ClassVar = ["nan", "NaN", "-nan", "inf", "-inf", "+inf", "Infinity", "-Infinity", "1e999", "-1e999"]

    @pytest.mark.parametrize(
        ("text", "value"),
        [
            ("nan", math.nan),
            ("NaN", math.nan),
            ("-nan", math.nan),
            ("inf", math.inf),
            ("-inf", -math.inf),
            ("+inf", math.inf),
            ("Infinity", math.inf),
            ("-Infinity", -math.inf),
            ("1e999", math.inf),
            ("-1e999", -math.inf),
            ("infinite", ReadError("the 'value' cell 'infinite' is not a number: row 2")),
            (
                "1e-400",
                ReadError("the 'value' cell '1e-400' is not a number a float holds: it underflows to 0.0: row 2"),
            ),
            (" inf", ReadError("the 'value' cell ' inf' is not a number: row 2")),
            ("1.5", 1.5),
            ("", None),
        ],
    )
    def test_a_csv_reads_the_words_for_nan_and_infinity_and_refuses_other_text(
        self, text: str, value: float | ReadError | None
    ) -> None:
        body = f"name,value\na,{text}\nb,2\n".encode()
        outcome = value if isinstance(value, ReadError) else [self.Ratio("a", value), self.Ratio("b", 2.0)]
        _hold(
            body,
            outcome,
            fr.Reader(self.Ratio, fr.Csv()).rows,
            # typed in polars, not natively: a cleaner reads the column whole
            fr.Reader(self.Ratio, fr.Csv(), cells=[fr.Thousands()]).rows,
        )

    @pytest.mark.parametrize("text", _TEXTS)
    def test_every_other_float_field_still_refuses_them_naming_the_row(self, text: str) -> None:
        with pytest.raises(ReadError, match=r"^the \['value'\] column holds NaN or an infinity, .*: row 2$"):
            fr.Reader(self.Plain, fr.Csv()).rows(f"name,value\na,{text}\n".encode())

    @pytest.mark.parametrize(
        ("rows", "outcome", "number_text"),
        [
            (
                [["a", float("inf")], ["b", 2.0]],
                [Ratio("a", math.inf), Ratio("b", 2.0)],
                [Texted("a", math.inf), Texted("b", 2.0)],
            ),
            (
                [["a", float("-inf")], ["b", "x"]],
                ReadError("the 'value' cell 'x' is not a number cell: row 3"),
                ReadError("the 'value' cell 'x' is not a number: row 3"),
            ),
            (
                [["a", "nan"], ["b", 2.0]],
                ReadError("the 'value' cell 'nan' is not a number cell: row 2"),
                ReadError("the 'value' cell 'nan' is not a number: row 2"),
            ),
            (
                [["a", "inf"], ["b", 2.0]],
                ReadError("the 'value' cell 'inf' is not a number cell: row 2"),
                ReadError("the 'value' cell 'inf' is not a number: row 2"),
            ),
            (
                [["a", "1e999"], ["b", 2.0]],
                ReadError("the 'value' cell '1e999' is not a number cell: row 2"),
                ReadError("the 'value' cell '1e999' is not a number: row 2"),
            ),
            (
                [["a", "Infinity"], ["b", 2.0]],
                ReadError("the 'value' cell 'Infinity' is not a number cell: row 2"),
                ReadError("the 'value' cell 'Infinity' is not a number: row 2"),
            ),
        ],
    )
    def test_a_sheet_reads_an_infinite_number_cell_and_refuses_text(
        self, rows: list[list[Cell]], outcome: object, number_text: object
    ) -> None:
        body = workbook({"S": [["name", "value"], *rows]})
        _hold(body, outcome, fr.Reader(self.Ratio, fr.Sheet()).rows)
        _hold(body, number_text, fr.Reader(self.Texted, fr.Sheet()).rows)

    def test_a_sheet_s_number_cell_of_nan_is_nan(self) -> None:
        body = workbook({"S": [["name", "value"], ["a", float("nan")]]})
        assert repr(fr.Reader(self.Ratio, fr.Sheet()).rows(body)) == repr([self.Ratio("a", float("nan"))])
        with pytest.raises(ReadError, match=r"^the \['value'\] column holds NaN"):
            fr.Reader(self.Plain, fr.Sheet()).rows(body)

    @pytest.mark.parametrize(
        "kind",
        [Annotated[int, NonFinite()], Annotated[str, NonFinite()], Annotated[dt.date | None, NonFinite()]],
        ids=["int", "str", "date"],
    )
    def test_a_field_that_is_no_float_refuses_it_when_built(self, kind: object) -> None:
        row = msgspec.defstruct("Row", [("value", kind)], frozen=True)
        with pytest.raises(LayoutError, match=r"^the field 'value' is no float, so it takes no NonFinite$"):
            fr.Reader(row, fr.Csv())

    class Observation(msgspec.Struct, frozen=True, gc=False):
        """An SDMX-CSV observation: an ``OBS_VALUE`` of NaN or an infinity in SDMX's words alone."""

        key: Annotated[str, Label("KEY")]
        obs_value: Annotated[float | None, Label("OBS_VALUE"), NonFinite(nan="NaN", inf="INF", minus_inf="-INF")]
        action: Annotated[str | None, Label("ACTION")] = None

    @staticmethod
    def _sdmx_csv(cells: Sequence[fx.Cleaner] = ()) -> fr.Reader[TestANonFiniteField.Observation]:
        """Return a reader of SDMX-CSV: every line ended, ``ACTION`` there only at times."""
        table = fr.Header(header=fr.Headers(lacking=((), ("action",))))
        return fr.Reader(
            TestANonFiniteField.Observation, fr.Csv(final_line_ending=True), table=table, cells=cells, empty=True
        )

    @pytest.mark.parametrize(
        ("text", "value"),
        [
            ("NaN", math.nan),
            ("INF", math.inf),
            ("-INF", -math.inf),
            ("-1.5e-3", -1.5e-3),
            (".5", 0.5),
            ("1.", 1.0),
            ("", None),
            ("nan", ReadError("the 'OBS_VALUE' cell 'nan' is not a number: row 2")),
            ("inf", ReadError("the 'OBS_VALUE' cell 'inf' is not a number: row 2")),
            ("-nan", ReadError("the 'OBS_VALUE' cell '-nan' is not a number: row 2")),
            ("Infinity", ReadError("the 'OBS_VALUE' cell 'Infinity' is not a number: row 2")),
            ("1e400", ReadError("the 'OBS_VALUE' cell '1e400' is not a number: row 2")),
            ("-1e400", ReadError("the 'OBS_VALUE' cell '-1e400' is not a number: row 2")),
            ("1.5 ", ReadError("the 'OBS_VALUE' cell '1.5 ' is not a number: row 2")),
        ],
    )
    @pytest.mark.parametrize("action", [b"", b",ACTION"])
    def test_an_sdmx_csv_reads_sdmx_s_words_for_nan_and_infinity_and_refuses_other_text(
        self, text: str, value: float | ReadError | None, action: bytes
    ) -> None:
        rows = [b"K," + text.encode() + action.replace(b"ACTION", b"I"), b"K,2" + action.replace(b"ACTION", b"I")]
        body = b"\r\n".join([b"KEY,OBS_VALUE" + action, *rows, b""])
        acted = "I" if action else None
        outcome = (
            value
            if isinstance(value, ReadError)
            else [self.Observation("K", value, acted), self.Observation("K", 2.0, acted)]
        )
        _hold(
            body,
            outcome,
            self._sdmx_csv().rows,
            # typed in polars, not natively: a cleaner reads the column whole
            self._sdmx_csv([fr.Thousands()]).rows,
        )

    def test_an_sdmx_csv_s_header_alone_is_no_rows_and_a_wrong_word_names_its_row_in_the_file(self) -> None:
        assert self._sdmx_csv().rows(b"KEY,OBS_VALUE\r\n") == []
        body = b"KEY,OBS_VALUE\r\nK,1\r\nK,inf\r\n"
        with pytest.raises(ReadError, match=r"^the 'OBS_VALUE' cell 'inf' is not a number: row 3$") as caught:
            self._sdmx_csv().rows(body)
        assert caught.value.row == 3

    @pytest.mark.parametrize("cells", [(), (fr.Thousands(),)], ids=["native", "polars"])
    def test_an_obs_value_of_spaces_alone_is_refused_unless_padded(self, cells: Sequence[fx.Cleaner]) -> None:
        body = b"KEY,OBS_VALUE\r\nK, \r\n"
        with pytest.raises(ReadError, match=r"^the 'OBS_VALUE' cell ' ' is not a number: row 2$"):
            self._sdmx_csv(cells).rows(body)
        # a file a Padded() cleaner reads pads its cells, so one of spaces alone is empty
        assert self._sdmx_csv([fr.Padded()]).rows(body) == [self.Observation("K", None)]

    @pytest.mark.parametrize(
        ("annotation", "words"),
        [
            (
                Annotated[float | None, NonFinite(nan="NaN")],
                r"^the field 'value' writes \['NaN'\] as its values, which",
            ),
            (
                Annotated[bool | None, Flag(true="Y", false="N")],
                r"^the field 'value' writes \['N'\] as its values, which the",
            ),
        ],
        ids=["a NonFinite word", "a Flag word"],
    )
    def test_a_word_for_a_value_that_is_a_word_for_no_value_is_refused_when_built(
        self, annotation: object, words: str
    ) -> None:
        row = msgspec.defstruct("Row", [("value", annotation)])
        with pytest.raises(LayoutError, match=words):
            fr.Reader(row, fr.Csv(), null_values=["NaN", "N"])

    def test_a_signed_infinity_is_no_word_of_sdmx_s(self) -> None:
        body = b"KEY,OBS_VALUE\r\nK,+INF\r\n"
        for reader in (self._sdmx_csv(), self._sdmx_csv([fr.Thousands()])):
            with pytest.raises(ReadError, match=r"^the 'OBS_VALUE' cell '\+INF' is not a number: row 2$"):
                reader.rows(body)

    class Rate(msgspec.Struct, frozen=True, gc=False):
        value: Annotated[float | None, NonFinite(nan="NaN")]

    @pytest.mark.parametrize("cells", [(), (fr.Thousands(),)], ids=["native", "polars"])
    def test_a_value_its_words_do_not_name_is_never_written(self, cells: Sequence[fx.Cleaner]) -> None:
        reader = fr.Reader(self.Rate, fr.Csv(), cells=cells)
        assert repr(reader.rows(b"value\nNaN\n1\n")) == repr([self.Rate(math.nan), self.Rate(1.0)])
        with pytest.raises(ReadError, match=r"^the 'value' cell 'INF' is not a number: row 3$"):
            reader.rows(b"value\nNaN\nINF\n")

    def test_a_word_is_read_trimmed_where_its_format_trims_a_number(self) -> None:
        def derived(*cells: str) -> fr.Reader[TestANonFiniteField.Rate]:
            """Return a reader of *cells*, read in a format that trims a number (``Derived``'s, a text table's)."""
            frame = pl.DataFrame({"value": list(cells)})
            return fr.Reader(self.Rate, fr.Derived(inner=fr.Reader(self.Rate, fr.Csv()), transform=lambda _, __: frame))

        body = b"value\n1\n"
        assert repr(derived(" NaN ", " 1.5").rows(body)) == repr([self.Rate(math.nan), self.Rate(1.5)])
        with pytest.raises(ReadError, match=r"^the 'value' cell '\\tinf' is not a number: row 2$"):
            derived(" NaN ", "\tinf").rows(body)

    @pytest.mark.parametrize(
        ("words", "message"),
        [
            ({"nan": "INF"}, r"writes NaN as 'INF', which polars reads as inf$"),
            ({"inf": "-INF"}, r"writes positive infinity as '-INF', which polars reads as -inf$"),
            ({"minus_inf": "INF"}, r"writes negative infinity as 'INF', which polars reads as inf$"),
            ({"nan": "NA"}, r"writes NaN as 'NA', which polars reads as no number$"),
            ({"nan": " NaN"}, r"writes NaN as ' NaN', which polars reads as no number$"),
            ({"nan": ""}, r"writes NaN as '', which polars reads as no number$"),
        ],
    )
    def test_a_word_that_is_none_of_its_value_s_is_refused_when_built(
        self, words: dict[str, typing.Any], message: str
    ) -> None:
        row = msgspec.defstruct("Row", [("value", Annotated[float, NonFinite(**words)])], frozen=True)
        with pytest.raises(LayoutError, match=r"^the field 'value''s NonFinite " + message):
            fr.Reader(row, fr.Csv())

    def test_a_sheet_storing_its_numbers_writes_no_word_and_refuses_them_when_built(self) -> None:
        with pytest.raises(LayoutError, match=r"^the fields \['obs_value'\] name NonFinite's words, and a sheet"):
            fr.Reader(self.Observation, fr.Sheet())
        fr.Reader(TestANonFiniteField.Ratio, fr.Sheet())  # NonFinite() alone reads a sheet's NaN and infinities


class TestACarriedField:
    """A group's label written on its first row alone (``Carried``), each empty cell the one above."""

    class Holding(msgspec.Struct, frozen=True, gc=False):
        sector: Annotated[str, Label("SECTOR"), Carried()]
        name: Annotated[str, Label("NAME")]
        value: Annotated[float, Label("VALUE")]

    class Dated(msgspec.Struct, frozen=True, gc=False):
        """A sheet's group of a date cell and an optional note, carried by their kinds."""

        day: Annotated[dt.date, Label("Day"), Carried()]
        note: Annotated[str | None, Label("Note"), Carried()]
        count: Annotated[int, Label("Count")]

    class Record(msgspec.Struct, frozen=True, gc=False):
        group: Annotated[str, Label("g"), Carried()]
        key: str
        value: int | None

    @pytest.mark.parametrize(
        ("body", "outcome"),
        [
            (
                b"SECTOR,NAME,VALUE\nBanks,a,1\n,b,2\nOil,c,3\n,d,4\n",
                [
                    Holding("Banks", "a", 1.0),
                    Holding("Banks", "b", 2.0),
                    Holding("Oil", "c", 3.0),
                    Holding("Oil", "d", 4.0),
                ],
            ),
            (
                b"SECTOR,NAME,VALUE\n,a,1\nBanks,b,2\n",
                ReadError(
                    "the ['SECTOR'] columns have an empty cell, a short row or no column, and every cell holds a "
                    "value: row 2"
                ),
            ),
            (b"SECTOR,NAME,VALUE\nBanks,a,1\n,b,x\n", ReadError("the 'VALUE' cell 'x' is not a number: row 3")),
        ],
        ids=["groups", "a first row without its group", "a bad cell below"],
    )
    def test_a_csv_carries_its_groups_down(self, body: bytes, outcome: object) -> None:
        _hold(body, outcome, fr.Reader(self.Holding, fr.Csv()).rows)

    def test_a_first_row_without_its_group_is_refused_as_an_empty_cell(self) -> None:
        with pytest.raises(ReadError, match=r"^the \['SECTOR'\] columns have an empty cell, .*: row 2$"):
            fr.Reader(self.Holding, fr.Csv()).rows(b"SECTOR,NAME,VALUE\n,a,1\n")

    def test_a_cell_is_carried_once_cleaned_and_blanked(self) -> None:
        reader = fr.Reader(self.Holding, fr.Csv(), cells=[fr.Padded()], null_values=["-"])
        assert reader.rows(b"SECTOR,NAME,VALUE\nBanks ,a,1\n   ,b,2\n-,c,3\n") == [
            self.Holding("Banks", "a", 1.0),
            self.Holding("Banks", "b", 2.0),
            self.Holding("Banks", "c", 3.0),
        ]

    @pytest.mark.parametrize(
        ("rows", "outcome"),
        [
            (
                [[_DAY, "x", 1], [None, None, 2], [dt.date(2026, 2, 3), None, 3], [None, "y", 4]],
                [
                    Dated(_DAY, "x", 1),
                    Dated(_DAY, "x", 2),
                    Dated(dt.date(2026, 2, 3), "x", 3),
                    Dated(dt.date(2026, 2, 3), "y", 4),
                ],
            ),
            (
                [[None, "x", 1], [_DAY, None, 2]],
                ReadError(
                    "the ['Day'] columns have an empty cell, a short row or no column, and every cell holds a value: "
                    "row 2"
                ),
            ),
            ([[_DAY, None, 1], [None, None, 2]], [Dated(_DAY, None, 1), Dated(_DAY, None, 2)]),
        ],
        ids=["groups", "a first row without its date", "no note at all"],
    )
    def test_a_sheet_carries_each_cell_by_its_kind(self, rows: list[list[Cell]], outcome: object) -> None:
        body = workbook({"S": [["Day", "Note", "Count"], *rows]})
        _hold(body, outcome, fr.Reader(self.Dated, fr.Sheet()).rows)

    def test_a_long_table_s_record_is_carried_down_its_wide_rows(self) -> None:
        reader = fr.Reader(self.Record, fr.Csv(), shape=fr.Long(keys=re.compile(r"VX\d")))
        assert reader.rows(b"g,VX1,VX2\na,1,2\n,3,\nb,,4\n") == [
            self.Record("a", "VX1", 1),
            self.Record("a", "VX2", 2),
            self.Record("a", "VX1", 3),
            self.Record("a", "VX2", None),
            self.Record("b", "VX1", None),
            self.Record("b", "VX2", 4),
        ]

    @pytest.mark.parametrize(
        "shape",
        [fr.Long(keys=re.compile(r"VX\d"), empty_cells="drop"), fr.Long(keys=re.compile(r"VX\d"), by_key=True)],
        ids=["drop", "by key"],
    )
    def test_a_long_table_out_of_the_wide_table_s_order_refuses_it_when_built(self, shape: fr.Long) -> None:
        with pytest.raises(LayoutError, match=r"^the fields \['group'\] are carried down the long table's rows"):
            fr.Reader(self.Record, fr.Csv(), shape=shape)

    def test_a_cell_field_refuses_it_when_built(self) -> None:
        class Stated(msgspec.Struct, frozen=True, gc=False):
            code: Annotated[str, At("A1"), Carried()]
            name: Annotated[str, Label("Name")]

        with pytest.raises(LayoutError, match=r"^the field 'code' is a Cell's, one cell for every row, so it carries"):
            fr.Reader(Stated, fr.Sheet())


class TestANumberedField:
    """``Numbered(of=...)``: a field no cell holds, each row's number in its file or its place in its table."""

    class Named(msgspec.Struct, frozen=True, gc=False):
        row: Annotated[int, fr.Numbered(of="file")]
        name: Annotated[str, Label("Name")]

    class Placed(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        place: Annotated[int, fr.Numbered(of="table", start=0)]

    def test_a_csv_row_is_its_line_a_cell_over_several_its_first(self) -> None:
        assert fr.Reader(self.Named, fr.Csv()).rows(b'Name\n"a\nb"\nc\n') == [
            self.Named(2, "a\nb"),
            self.Named(4, "c"),
        ]
        below = fr.Reader(self.Named, fr.Csv(), table=fr.Header(header_row=2))
        assert below.rows(b"A title\nName\na\n") == [self.Named(3, "a")]

    @pytest.mark.parametrize(
        ("header_row", "rows"),
        [
            (1, [Named(2, "a"), Named(3, "b")]),  # the sheet's one-load read
            (3, [Named(4, "a"), Named(5, "b")]),
        ],
    )
    def test_a_sheet_row_is_its_sheet_row(self, header_row: int, rows: list[TestANumberedField.Named]) -> None:
        body = workbook({"S": [*([["A title"]] * (header_row - 1)), ["Name"], ["a"], ["b"]]})
        reader = fr.Reader(self.Named, fr.Sheet(), table=fr.Header(header_row=header_row))
        assert reader.rows(body) == rows

    def test_a_place_counts_from_start_wherever_the_field_stands(self) -> None:
        assert fr.Reader(self.Placed, fr.Csv()).rows(b"Name\na\nb\n") == [self.Placed("a", 0), self.Placed("b", 1)]

    @pytest.mark.parametrize("header", [b"Name,extra", b"row,Name"])
    def test_a_header_naming_another_column_or_the_numbered_one_is_refused(self, header: bytes) -> None:
        with pytest.raises(UnknownLayoutError, match=r"^the header \[.*\] is not \['Name'\]$"):
            fr.Reader(self.Named, fr.Csv()).rows(header + b"\na,1\n")

    class Dated(msgspec.Struct, frozen=True, gc=False):
        """A long table whose records no label tells apart: each is its sheet row."""

        row: Annotated[int, fr.Numbered(of="file")]
        name: Annotated[str, Label("Name")]
        year: str
        value: float | None

    _YEARS = re.compile(r"\d{4}")

    @pytest.mark.parametrize("empty_cells", ["keep", "drop"])
    def test_a_long_table_s_rows_are_numbered_by_the_sheet_row_they_come_from(
        self, empty_cells: Literal["keep", "drop"]
    ) -> None:
        body = workbook({"S": [["A title"], ["Name", "2025", "2026"], ["a", 1.5, None], ["a", 2.5, 3.5]]})
        long = fr.Long(keys=self._YEARS, empty_cells=empty_cells)
        reader = fr.Reader(self.Dated, fr.Sheet(), table=fr.Header(header_row=2), shape=long)
        expected = [self.Dated(3, "a", "2025", 1.5), self.Dated(4, "a", "2025", 2.5), self.Dated(4, "a", "2026", 3.5)]
        if empty_cells == "keep":
            expected.insert(1, self.Dated(3, "a", "2026", None))
        assert reader.rows(body) == expected

    def test_a_long_header_opening_with_a_key_is_refused(self) -> None:
        body = workbook({"S": [["A title"], ["2025", "Name", "2026"], [1.5, "a", 2.5]]})
        reader = fr.Reader(self.Dated, fr.Sheet(), table=fr.Header(header_row=2), shape=fr.Long(keys=self._YEARS))
        with pytest.raises(UnknownLayoutError, match=r"^the header opens \['2025'\], not the record's \['Name'\]$"):
            reader.rows(body)

    def test_a_scattered_record_of_an_empty_label_is_the_first_column(self) -> None:
        class Unheaded(msgspec.Struct, frozen=True, gc=False):
            row: Annotated[int, fr.Numbered(of="file")]
            name: Annotated[str, Label("")]
            year: str
            value: float | None

        body = workbook({"S": [["A title"], [None, "2025", "2026"], ["a", 1.5, 2.5]]})
        long = fr.Long(keys=self._YEARS, scattered=True)
        reader = fr.Reader(Unheaded, fr.Sheet(), table=fr.Header(header_row=2), shape=long)
        expected = [Unheaded(3, "a", "2025", 1.5), Unheaded(3, "a", "2026", 2.5)]
        assert reader.rows(body) == expected

    def test_a_long_table_s_rows_from_one_row_share_its_place(self) -> None:
        class Keyed(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            place: Annotated[int, fr.Numbered(of="table")]
            year: str
            value: float

        body = b"Name,2025,2026\na,1,2\nb,3,4\n"
        by_key = fr.Reader(Keyed, fr.Csv(), shape=fr.Long(keys=self._YEARS, by_key=True))
        assert [(row.name, row.place, row.year) for row in by_key.rows(body)] == [
            ("a", 1, "2025"),
            ("b", 2, "2025"),
            ("a", 1, "2026"),
            ("b", 2, "2026"),
        ]

    @pytest.mark.parametrize(
        ("annotation", "words"),
        [
            (Annotated[str, fr.Numbered(of="file")], "so it is an int, each row's number"),
            (Annotated[int | None, fr.Numbered(of="file")], "so it is an int, each row's number"),
            (Annotated[int, fr.Numbered(of="file"), Label("Row")], "no cell holds it and it takes no Label"),
            (Annotated[int, fr.Numbered(of="file", start=0)], "which numbers its rows itself, from no 0"),
            (Annotated[int, fr.Numbered(of="sheet")], r"Numbered's of is 'sheet', not one of \['file', 'table'\]$"),  # ty: ignore[invalid-argument-type]
            (Annotated[int, fr.Numbered(of="file"), fr.Numbered(of="table")], "Numbered 2 times"),
            (Annotated[int, fr.Numbered(of="table", start=1.5)], r"Numbered's start is 1\.5, not an int$"),  # ty: ignore[invalid-argument-type]
            (Annotated[int, fr.Numbered(of="file"), fr.Spilled()], "no cell holds it and it takes no Spilled"),
        ],
        ids=["a str", "an optional int", "a label", "a start", "neither", "twice", "a start of no int", "spilled"],
    )
    def test_a_numbered_field_declared_wrong_is_refused_when_built(self, annotation: object, words: str) -> None:
        row = msgspec.defstruct("Row", [("row", annotation), ("name", str)])
        with pytest.raises(LayoutError, match=words):
            fr.Reader(row, fr.Csv())

    def test_a_new_type_of_an_int_is_numbered_as_an_int_is(self) -> None:
        row_id = typing.NewType("row_id", int)
        row = msgspec.defstruct("Row", [("row", Annotated[row_id, fr.Numbered(of="file")]), ("name", str)])
        assert fr.Reader(row, fr.Csv()).rows(b"name\na\n") == [row(2, "a")]

    def test_a_sheet_header_below_row_1_numbers_the_sheet_s_rows_as_its_grid_does(self) -> None:
        class Coded(msgspec.Struct, frozen=True, gc=False):
            row: Annotated[int, fr.Numbered(of="file")]
            name: Annotated[str, Label("Name")]
            code: Annotated[str, Label("Code")]

        body = workbook({"S": [[], [], ["Name", "Code"], ["a", "b"], ["c", "d"]]})
        assert fr.Reader(Coded, fr.Sheet(), table=fr.Header(header_row=3)).rows(body) == [
            Coded(4, "a", "b"),
            Coded(5, "c", "d"),
        ]

    def test_a_field_whose_label_is_a_numbered_field_s_name_is_its_own_column(self) -> None:
        class Shared(msgspec.Struct, frozen=True, gc=False):
            row: Annotated[int, fr.Numbered(of="file")]
            name: Annotated[str, Label("row")]

        for reader, body in (
            (fr.Reader(Shared, fr.Csv()), b"row\na\nb\n"),
            (fr.Reader(Shared, fr.Sheet()), workbook({"S": [["row"], ["a"], ["b"]]})),
        ):
            assert reader.rows(body) == [Shared(2, "a"), Shared(3, "b")]

    @pytest.mark.parametrize(
        ("table", "words"),
        [
            (fr.Trailer(re.compile(r"END (?P<row>\d+)")), r"^the table finder states the fields \['row'\], which are"),
            (fr.Given({"row": "5"}), r"^the table finder states the fields \['row'\], which are Numbered"),
            (fr.Headerless(fields=["row", "name"]), r"no fields of the row read from its cells"),
        ],
        ids=["a trailer's group", "a given value", "a headerless field"],
    )
    def test_a_stage_naming_a_numbered_field_is_refused(self, table: fx.TableFinder, words: str) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(self.Named, fr.Csv(), table=table).rows(b"a\nEND 9\n")

    def test_a_part_s_group_naming_a_numbered_field_is_refused_when_built(self) -> None:
        with pytest.raises(LayoutError, match=r"^the source's groups \['row'\] name Numbered fields, which no stage"):
            fr.Reader(self.Named, fr.Csv(), source=fr.Zip(re.compile(r"(?P<row>\d+)\.csv"), every=True))

    def test_a_stage_that_states_a_numbered_field_on_a_read_is_refused(self) -> None:
        @dataclasses.dataclass(frozen=True)
        class Stamping:
            stated: typing.ClassVar[frozenset[str]] = frozenset()
            vouches: typing.ClassVar[bool] = False

            def find(self, grid: fx.Grid, read: fx.ReadContext) -> fx.Table:
                read.stated["row"] = "7"  # as a finder of one's own may, past its stated
                return fr.Header().find(grid, read)

        with pytest.raises(LayoutError, match=r"^the fields \['row'\] are Numbered, so no stage states them"):
            fr.Reader(self.Named, fr.Csv(), table=Stamping()).rows(b"Name\na\n")

    def test_a_long_table_s_record_whose_cells_are_dropped_keeps_its_place(self) -> None:
        class Placed(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[str, Label("Name")]
            place: Annotated[int, fr.Numbered(of="table")]
            year: str
            value: float

        body = b"Name,2025,2026\na,1,2\nb,,\nc,3,4\n"
        reader = fr.Reader(Placed, fr.Csv(), shape=fr.Long(keys=self._YEARS, empty_cells="drop"))
        assert [(row.name, row.place) for row in reader.rows(body)] == [("a", 1), ("a", 1), ("c", 3), ("c", 3)]


def _any(stage: object) -> typing.Any:  # noqa: ANN401 (a stage of another kind, handed where its kind is typed)
    """Return *stage* as ``Any``, so a test hands a reader a stage of the wrong kind on purpose."""
    return stage


class _Counted(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    count: Annotated[int, Label("Count")]


class TestAWrappedFinder:
    """A finder that wraps another (``Given``, ``Beside``, ``Sectioned``) shows the reader its finder's header rule."""

    class Titled(msgspec.Struct, frozen=True, gc=False):
        table: str
        name: Annotated[str, Label("Name", alternatives=("Title",))]  # an alternative a header read by name takes
        count: Annotated[int, Label("Count")]

    @staticmethod
    def _wrapped(inner: fx.TableFinder) -> list[fx.TableFinder]:
        return [
            fr.Given({"table": "T"}, table=inner),
            fr.Given({"table": "T"}, table=fr.Beside(table=inner)),
            fr.Given({"table": "T"}, table=fr.Sectioned(re.compile(r"Count\tTitle"), table=inner)),
        ]

    def test_a_label_s_alternative_is_read_through_it(self) -> None:
        body = workbook({"S": [["Count", "Title"], [1, "a"]]})  # a sheet's, as Beside reads one
        for finder in self._wrapped(fr.Header(header=fr.Named())):
            assert fr.Reader(self.Titled, fr.Sheet(), table=finder).rows(body) == [self.Titled("T", "a", 1)]

    def test_its_finder_s_rule_is_checked_when_the_reader_is_built(self) -> None:
        for finder in self._wrapped(fr.Header(header=fr.Named(required=["nope"]))):
            with pytest.raises(LayoutError, match=r"^the required fields \['nope'\] are no fields read from a column$"):
                fr.Reader(self.Titled, fr.Csv(), table=finder)

    def test_a_finder_that_reads_by_name_reads_so_through_it(self) -> None:
        class Filer(msgspec.Struct, frozen=True, gc=False):
            table: str
            cik: Annotated[str, Label("CIK", alternatives=("Cik",))]
            n: Annotated[int | None, Label("N")]

        for finder in (
            fr.Given({"table": "T"}, table=fr.Found(key="cik")),
            fr.Given({"table": "T"}, table=fr.Sectioned(re.compile("Title"), table=fr.Found(key="cik"))),
        ):
            assert fr.Reader(Filer, fr.Csv(), table=finder).rows(b"Title\nCik,N\n1,2\n") == [Filer("T", "1", 2)]
        beside = fr.Reader(
            Filer, fr.Sheet(), table=fr.Given({"table": "T"}, table=fr.Beside(table=fr.Found(key="cik")))
        )
        assert beside.rows(workbook({"S": [["Title"], ["Cik", "N"], ["1", 2]]})) == [Filer("T", "1", 2)]

    def test_a_finder_of_one_s_own_over_a_header_read_by_name_declares_its_rule_and_reads(self) -> None:
        class Counted(msgspec.Struct, frozen=True, gc=False):
            name: Annotated[
                str, Label("Name", alternatives=("Title",))
            ]  # an alternative only a header read by name takes
            count: Annotated[int, Label("Count")]

        @dataclasses.dataclass(frozen=True, kw_only=True)
        class Commented:
            """A finder of one's own: the table below a file's ``#`` lines, its header read by name."""

            inner: fr.Header = dataclasses.field(default_factory=lambda: fr.Header(header=fr.Named()))
            stated: typing.ClassVar[frozenset[str]] = frozenset()
            vouches: typing.ClassVar[bool] = False

            def find(self, grid: fx.Grid, read: fx.ReadContext) -> fx.Table:
                comments = next((at for at, raw in enumerate(grid.raw) if not raw.startswith("#")), grid.height)
                return self.inner.find(grid.slice(comments), read)

        @dataclasses.dataclass(frozen=True, kw_only=True)
        class Declared(Commented):
            @property
            def header(self) -> fx.HeaderRule | None:
                """The rule its header is read by: the reader checks it, and reads its ``by_name``."""
                return self.inner.header

        body = b"# a note\nCount,Title\n1,a\n"
        assert fr.Reader(Counted, fr.Csv(), table=Declared()).rows(body) == [Counted("a", 1)]
        with pytest.raises(LayoutError, match=r"^the fields \['name'\] name Label alternatives, which only a header"):
            fr.Reader(Counted, fr.Csv(), table=Commented())  # it reads by name, but does not say so

    def test_its_finder_s_rule_takes_no_shape(self) -> None:
        for finder in self._wrapped(fr.Header(header=fr.Headers())):
            with pytest.raises(LayoutError, match="a reader takes one"):
                fr.Reader(self.Titled, fr.Csv(), table=finder, shape=fr.Long(keys=re.compile(r"\d{4}")))


class TestOneBuildTimeCheck:
    """``check(columns, stages)``: every kind of stage's own check, which the reader calls when it is built."""

    class Count(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        count: Annotated[int | None, Label("Count")]

    def test_each_stage_is_handed_its_columns_and_the_reader_s_stages_through_the_stage_holding_it(self) -> None:
        seen: dict[str, tuple[list[tuple[str, bool]], fx.Stages]] = {}

        def noted(kind: str) -> typing.Callable[[typing.Any, Sequence[Column], fx.Stages], None]:
            def check(self: object, columns: Sequence[Column], stages: fx.Stages) -> None:
                del self
                seen[kind] = ([(column.field, column.required) for column in columns], stages)

            return check

        class Opened:  # a source of one's own, under a Transcoded
            check = noted("source")

            def open(self, body: bytes, read: fx.ReadContext) -> typing.ContextManager[fx.Stream]:
                del read
                return contextlib.nullcontext(io.BytesIO(body))

        class Unchanged:  # a cleaner of one's own
            check = noted("cleaner")

            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                del column
                return cells

        class Ordered:  # a header rule of one's own: the struct's labels in order
            check = noted("rule")

            def match(self, table: fx.Table, read: fx.ReadContext) -> fx.Table:
                del read
                return table

        source = fr.Transcoded(["utf-8"], source=Opened())
        reader = fr.Reader(self.Count, fr.Csv(), source=source, cells=Unchanged(), table=fr.Header(header=Ordered()))
        assert reader.rows(b"Name,Count\na,1\n") == [self.Count("a", 1)]
        assert sorted(seen) == ["cleaner", "rule", "source"]
        for columns, stages in seen.values():
            assert columns == [("name", True), ("count", False)]  # each Column says whether it holds a value always
            assert (stages.format, stages.table, stages.shape, stages.source) == (
                fr.Csv(),
                fr.Header(header=stages.table.header),  # ty: ignore[unresolved-attribute] (a Header's)
                None,
                source,
            )
        assert fr.Reader(self.Count, fr.Csv()).rows(b"Name,Count\na,\n") == [self.Count("a", None)]

    def test_a_records_stage_is_checked_through_its_pdf(self) -> None:
        class Refusing:  # a records stage of one's own that reads no struct of a count
            def check(self, columns: Sequence[Column], stages: fx.Stages) -> None:
                if "count" in {column.field for column in columns}:
                    msg = f"no count is a record's, under {type(stages.format).__name__}"
                    raise LayoutError(msg)

            def records(
                self, lines: Sequence[PdfLine], layout: fr.Layout | None, read: fx.ReadContext
            ) -> list[dict[str, str]]:
                del lines, layout, read
                return []

        with pytest.raises(LayoutError, match=r"^no count is a record's, under Pdf$"):
            fr.Reader(self.Count, fr.Pdf(Refusing()))


def test_an_annotated_field_in_an_optional_reads_as_an_optional_annotated_one() -> None:
    """``Annotated[T, ...] | None`` is ``Annotated[T | None, ...]``, as msgspec reads it: its markers the field's."""

    class Spelled(msgspec.Struct, frozen=True, gc=False):
        rate: Annotated[float, Label("Rate")] | None
        count: typing.Optional[Annotated[int, Label("N")]]  # noqa: UP045 (the other spelling of it)

    assert fr.Reader(Spelled, fr.Csv()).rows(b"Rate,N\n1.5,\n,2\n") == [Spelled(1.5, None), Spelled(None, 2)]

    class Linked(msgspec.Struct, frozen=True, gc=False):
        path: Annotated[str, Label("File"), Link()] | None
        size: Annotated[int, Label("Size")]

    reader = fr.Reader(Linked, fr.Html())
    assert reader.rows(html.linked('<a href="/a.zip">A</a>', "B")) == [Linked("/a.zip", 7), Linked(None, 7)]


class TestAReaderStages:
    """A reader's stages, each checked when it is built: *cells* one cleaner or a sequence in order, *shape* one."""

    class Count(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        count: Annotated[int, Label("Count")]

    def test_one_cleaner_or_a_sequence_reads_in_order(self) -> None:
        body = b'Name,Count\n a ," 1,000 "\n'
        assert fr.Reader(self.Count, fr.Csv(), cells=fr.Padded()).rows(b"Name,Count\n a , 1\n") == [self.Count("a", 1)]
        assert fr.Reader(self.Count, fr.Csv(), cells=[fr.Padded(), fr.Thousands()]).rows(body) == [
            self.Count("a", 1000)
        ]
        with pytest.raises(ReadError, match="is not a whole number"):  # Thousands first meets the spaces unstripped
            fr.Reader(self.Count, fr.Csv(), cells=[fr.Thousands(), fr.Padded()]).rows(body)

    def test_none_is_no_stage_for_every_keyword(self) -> None:
        reader = fr.Reader(self.Count, fr.Csv(), table=None, shape=None, cells=None, source=None)
        assert reader.rows(b"Name,Count\na,1\n") == [self.Count("a", 1)]
        assert repr(reader) == f"Reader(Count, {fr.Csv()!r})"

    def test_cleaners_in_order_are_the_reader_s_own_whatever_the_caller_does_after(self) -> None:
        cleaners = [fr.Padded(), fr.Thousands()]
        reader = fr.Reader(self.Count, fr.Csv(), cells=(cleaner for cleaner in cleaners))
        cleaners.insert(0, fr.Thousands())
        assert reader.rows(b'Name,Count\n a ," 1,000 "\n') == [self.Count("a", 1000)]
        assert repr(reader) == f"Reader(Count, {fr.Csv()!r}, cells=[Padded(), Thousands()])"
        listed = [fr.Padded()]
        shown = repr(fr.Reader(self.Count, fr.Csv(), cells=listed))
        listed.append(fr.Thousands())
        assert shown == f"Reader(Count, {fr.Csv()!r}, cells=[Padded()])"

    def test_a_stage_that_is_a_named_tuple_is_one_stage(self) -> None:
        class Suffixed(typing.NamedTuple):
            suffix: str

            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                return cells + self.suffix if column.scalar is str else cells

        reader = fr.Reader(self.Count, fr.Csv(), cells=Suffixed("!"))
        assert reader.rows(b"Name,Count\na,1\n") == [self.Count("a!", 1)]
        assert repr(reader) == f"Reader(Count, {fr.Csv()!r}, cells={Suffixed('!')!r})"

    @pytest.mark.parametrize(
        ("keywords", "words"),
        [
            ({"cells": {fr.Padded()}}, "nor cleaners in order"),
            ({"cells": {"a": fr.Padded()}}, "nor cleaners in order"),
            ({"cells": "Padded"}, "nor cleaners in order"),
            ({"cells": [fr.Padded(), fr.Long(keys=re.compile("x"))]}, r"is no cleaner: it has no clean\(\)$"),
            ({"shape": [fr.Long(keys=re.compile("x"))]}, r"is no shape: it has no shape\(\), and a reader takes one"),
            ({"table": fr.Csv()}, r"is no table finder: it has no find\(\)$"),
            ({"source": fr.Csv()}, r"is no source: it has no open\(\)$"),
        ],
        ids=[
            "a set",
            "a mapping",
            "a text",
            "a shape among cleaners",
            "shapes",
            "a format as finder",
            "a format as source",
        ],
    )
    def test_a_stage_of_another_kind_is_refused_when_built(self, keywords: dict[str, typing.Any], words: str) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(self.Count, fr.Csv(), **keywords)

    def test_a_field_marker_as_the_format_is_refused_when_built(self) -> None:
        with pytest.raises(LayoutError, match=r"^Format\(.*\) is no format: it has no grid\(\)$"):
            fr.Reader(self.Count, fr.Format("%Y-%m-%d"))  # ty: ignore[invalid-argument-type] (a marker, no format)

    def test_a_header_rule_and_a_shape_are_refused_together(self) -> None:
        with pytest.raises(LayoutError, match="a reader takes one"):
            fr.Reader(self.Count, fr.Csv(), table=fr.Header(header=fr.Headers()), shape=fr.Long(keys=re.compile("x")))

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (lambda: fr.Reader(_Counted, _any(None)), r"^a reader reads its body by a format"),
            (lambda: fr.Reader(_Counted, _any(fr.Csv)), r"^Csv is a format's class, not a format"),
            (lambda: fr.Reader(_Counted, fr.Csv(), table=_any(fr.Header)), r"^Header is a table finder's class"),
            (lambda: fr.Reader(_Counted, fr.Csv(), cells=_any(fr.Padded)), r"^Padded is a cleaner's class"),
            (lambda: fr.Reader(_Counted, fr.Csv(), cells=_any([fr.Padded(), None])), r"^None is no cleaner"),
            (lambda: fr.Reader(_Counted, fr.Csv(), source=_any(fr.Zip)), r"^Zip is a source's class"),
            (lambda: fr.Given({}, table=_any(fr.Csv())), r"is no table finder: it has no find\(\)$"),
            (lambda: fr.Header(header=_any(fr.Long(keys=re.compile("x")))), r"is no header rule: it has no match\(\)$"),
            (lambda: fr.Transcoded(["cp1252"], source=_any(fr.Csv())), r"is no source: it has no open\(\)$"),
            (
                lambda: fr.Derived(inner=_any(fr.Csv()), transform=lambda frame, _: frame),
                r"^Derived reads its file through another",
            ),
            (
                lambda: fr.Derived(inner=fr.Reader(_Counted, fr.Csv()), transform=_any(None)),
                r"^Derived's transform makes the inner reader",
            ),
            (
                lambda: fr.Reader(
                    msgspec.defstruct("Row", [("n", Annotated[int, msgspec.Meta(pattern="^1")])]), fr.Csv()
                ),
                r"^the field 'n' is no text, so its Meta takes no pattern",
            ),
        ],
        ids=[
            "no format",
            "a format's class",
            "a finder's class",
            "a cleaner's class",
            "no cleaner",
            "a source's class",
            "a finder that is a format",
            "a rule that is a shape",
            "a source that is a format",
            "a format as inner",
            "no shape for Derived",
            "a pattern on an int",
        ],
    )
    def test_a_stage_that_is_none_of_its_kind_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()

    def test_a_protocol_s_own_stub_is_no_stage_and_a_static_method_is_one(self) -> None:
        class Unfinished(fx.Parser):
            """A format of one's own that leaves the protocol's grid() as it is."""

        with pytest.raises(LayoutError, match=r"its grid\(\) is the Parser protocol's, which reads nothing$"):
            fr.Reader(self.Count, _any(Unfinished)())

        class Upper:
            @staticmethod
            def clean(cells: pl.Series, column: Column) -> pl.Series:
                return cells.str.to_uppercase() if column.scalar is str else cells

        assert fr.Reader(self.Count, fr.Csv(), cells=Upper).rows(b"Name,Count\na,1\n") == [self.Count("A", 1)]

    def test_a_table_finder_without_its_attributes_is_refused_when_built(self) -> None:
        class Bare:
            def find(self, grid: fx.Grid, read: fx.ReadContext) -> fx.Table:
                return fr.Header().find(grid, read)

        with pytest.raises(LayoutError, match=r"is no table finder: it has no stated$"):
            fr.Reader(self.Count, fr.Csv(), table=_any(Bare()))


class TestAZipOfItsCountOfMembers:
    """``Zip(member=..., members=n)``: a zip holding *n* members alone."""

    @staticmethod
    def _zip(**members: bytes) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name, data in members.items():
                archive.writestr(_member(name), data)
        return out.getvalue()

    _ONE = re.compile(r"x\.csv")

    def test_a_zip_of_another_count_raises_naming_its_members(self) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(self._ONE, members=2))
        assert reader.rows(self._zip(**{"x.csv": b"Name\na\n", "readme.txt": b"notes"})) == [_WhereName("a")]
        with pytest.raises(UnknownLayoutError, match=r"^the zip holds \['x\.csv'\], not 2 members$"):
            reader.rows(self._zip(**{"x.csv": b"Name\na\n"}))

    def test_a_bare_body_is_no_zip_so_no_count(self) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(self._ONE, bare=True, members=1))
        assert reader.rows(b"Name\na\n") == [_WhereName("a")]
        assert reader.rows(self._zip(**{"x.csv": b"Name\nb\n"})) == [_WhereName("b")]
        with pytest.raises(UnknownLayoutError, match=r"not 1 member$"):
            reader.rows(self._zip(**{"x.csv": b"Name\nc\n", "y.csv": b"Name\nd\n"}))

    @pytest.mark.parametrize(
        ("members", "bare", "expected"),
        [
            ({"x.csv": b"Name\na\n"}, False, [_WhereName("a")]),
            (
                {"x.csv": b"Name\na\n", "y.csv": b"Name\nb\n"},
                False,
                pytest.raises(UnknownLayoutError, match=r"^the zip holds \['x\.csv', 'y\.csv'\], not 1 member$"),
            ),
            (
                {"y.csv": b"Name\nb\n"},
                False,
                pytest.raises(
                    UnknownLayoutError, match=r"^the zip holds 0 members matching x\\\.csv, not one: \['y\.csv'\]$"
                ),
            ),
            ({"x.csv": b"Name\na\n"}, True, [_WhereName("a")]),
            (
                {"x.csv": b"Name\na\n", "y.csv": b"Name\nb\n"},
                True,
                pytest.raises(UnknownLayoutError, match=r"^the zip holds \['x\.csv', 'y\.csv'\], not 1 member$"),
            ),
            (
                {"y.csv": b"Name\nb\n"},
                True,
                pytest.raises(
                    EncodingError,
                    match=r"^the body is not UTF-8: 'utf-8' codec can't decode byte 0x85 in position 14: "
                    r"invalid start byte$",
                ),
            ),
        ],
        ids=["one", "two", "none matching", "one, or bare", "two, or bare", "none matching, or bare"],
    )
    def test_a_zip_of_its_count_of_members_reads_and_another_raises(
        self, members: dict[str, bytes], *, bare: bool, expected: object
    ) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(self._ONE, bare=bare, members=1))
        _reads_as(reader.rows, self._zip(**members), expected)

    @pytest.mark.parametrize(
        "member", [re.compile(r".*\.csv"), re.compile(r"data/.*"), re.compile(r".*")], ids=["files", "folder", "all"]
    )
    @pytest.mark.parametrize("bare", [False, True])
    def test_a_folder_s_entry_is_no_member(self, member: re.Pattern[str], *, bare: bool) -> None:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(_member("data/"), b"")  # a folder's entry, as zip -r and shutil.make_archive write one
            archive.writestr(_member("data/x.csv"), b"Name\na\n")
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(member, members=1, bare=bare))
        assert reader.rows(out.getvalue()) == [_WhereName("a")]

    @pytest.mark.parametrize("members", [0, -1])
    def test_a_count_of_no_member_is_refused_when_built(self, members: int) -> None:
        with pytest.raises(LayoutError, match=f"^a zip holding its member holds one member or more, not {members}$"):
            fr.Zip(self._ONE, members=members)


def _reads_as(read: typing.Callable[[bytes], object], body: bytes, expected: object) -> None:
    """Hold *read* of *body* to *expected*: the rows it reads, or a ``pytest.raises`` of how it refuses the body."""
    if isinstance(expected, pytest.RaisesExc):
        with expected:
            read(body)
    else:
        assert read(body) == expected


class TestAZipOfParts:
    """``Zip(member=..., every=True)``: a table published as a zip of its parts."""

    class Daily(msgspec.Struct, frozen=True, gc=False):
        day: Annotated[dt.date, Format("%Y%m%d")]
        name: Annotated[str, Label("Name")]

    _DAYS = re.compile(r"NASDAQsh(?P<day>\d{8})\.txt")

    @staticmethod
    def _zip(**members: bytes) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name, data in members.items():
                archive.writestr(_member(name), data)
        return out.getvalue()

    @staticmethod
    def _reader(
        member: re.Pattern[str], row: type[msgspec.Struct], *, members: int | None = None, empty: bool = False
    ) -> fr.Reader[typing.Any]:
        """Return the reader of a zip of *member*'s parts, each a ``|``-separated table of *row*."""
        source = fr.Zip(member, members=members, every=True)
        return fr.Reader(row, fr.Csv(separator="|"), source=source, empty=empty)

    def test_a_folder_s_entry_is_no_part(self) -> None:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(_member("2026/"), b"")  # a folder's entry, as zip -r and shutil.make_archive write one
            for day, name in (("20261116", "A"), ("20261117", "B")):
                archive.writestr(_member(f"2026/NASDAQsh{day}.txt"), f"Name\n{name}\n".encode())
        reader = self._reader(re.compile(r"2026/NASDAQsh(?P<day>\d{8})\.txt"), self.Daily, members=2)
        assert reader.rows(out.getvalue()) == [
            self.Daily(dt.date(2026, 11, 16), "A"),
            self.Daily(dt.date(2026, 11, 17), "B"),
        ]

    def test_every_member_is_read_in_name_order_its_group_stating_the_day(self) -> None:
        body = self._zip(**{"NASDAQsh20260102.txt": b"Name\nb\nc\n", "NASDAQsh20260101.txt": b"Name\na\n"})
        days = [dt.date(2026, 1, 1), dt.date(2026, 1, 2), dt.date(2026, 1, 2)]
        expected = [self.Daily(day, name) for day, name in zip(days, "abc", strict=True)]
        assert self._reader(self._DAYS, self.Daily).rows(body) == expected

    def test_an_unnamed_group_states_nothing(self) -> None:
        body = self._zip(**{"part2.csv": b"Name\nb\n", "part1.csv": b"Name\na\n"})
        expected = [_WhereName("a"), _WhereName("b")]
        assert self._reader(re.compile(r"part(\d)\.csv"), _WhereName).rows(body) == expected

    @pytest.mark.parametrize(
        ("members", "expected"),
        [
            (2, [Daily(dt.date(2026, 1, 1), "a"), Daily(dt.date(2026, 1, 2), "b")]),
            (
                3,
                pytest.raises(
                    UnknownLayoutError,
                    match=r"^the zip holds \['NASDAQsh20260101\.txt', 'NASDAQsh20260102\.txt'\], not 3 members$",
                ),
            ),
        ],
        ids=["2", "3"],
    )
    def test_a_zip_of_its_count_reads_and_another_raises(self, members: int, expected: object) -> None:
        body = self._zip(**{"NASDAQsh20260101.txt": b"Name\na\n", "NASDAQsh20260102.txt": b"Name\nb\n"})
        _reads_as(self._reader(self._DAYS, self.Daily, members=members).rows, body, expected)

    @pytest.mark.parametrize(
        ("members", "held"),
        [
            ({}, r"\[\]"),
            ({"readme.txt": b"x"}, r"\['readme\.txt'\]"),
            ({"NASDAQsh20260101.txt": b"Name\na\n", "readme.txt": b"x"}, r"\['NASDAQsh20260101\.txt', 'readme\.txt'\]"),
        ],
        ids=["none", "no part", "a part and another"],
    )
    def test_a_zip_of_no_part_or_a_member_of_another_name_raises(self, members: dict[str, bytes], held: str) -> None:
        each = r"not one or more members, each matching NASDAQsh\(\?P<day>\\d\{8\}\)\\\.txt"
        with pytest.raises(UnknownLayoutError, match=rf"^the zip holds {held}, {each}$"):
            self._reader(self._DAYS, self.Daily).rows(self._zip(**members))

    def test_an_error_in_the_second_member_names_it(self) -> None:
        body = self._zip(**{"NASDAQsh20260101.txt": b"Name\na\n", "NASDAQsh20260102.txt": b"Name\nb|c\n"})
        reader = fr.Reader(self.Daily, fr.Csv(separator="|"), source=fr.Zip(self._DAYS, every=True))
        with pytest.raises(RaggedRowError, match=r"^row 2 has 2 fields, not the header's 1$") as caught:
            reader.rows(body)
        assert (caught.value.row, caught.value.member) == (2, "NASDAQsh20260102.txt")

    def test_a_name_stating_what_its_field_refuses_raises_naming_the_member(self) -> None:
        body = self._zip(**{"NASDAQsh20261301.txt": b"Name\na\n"})
        reader = fr.Reader(self.Daily, fr.Csv(separator="|"), source=fr.Zip(self._DAYS, every=True))
        with pytest.raises(
            ReadError, match=r"^the 'day' value '20261301' of the part's name is not a date written %Y%m%d$"
        ) as caught:
            reader.rows(body)
        assert (caught.value.row, caught.value.member) == (None, "NASDAQsh20261301.txt")

    @pytest.mark.parametrize(
        ("empty", "expected"),
        [(False, pytest.raises(EmptyBodyError, match=r"^the body is a header and no rows$")), (True, [])],
        ids=["False", "True"],
    )
    def test_a_part_of_no_rows_is_an_answer_and_a_table_of_none_follows_the_reader(
        self, *, empty: bool, expected: object
    ) -> None:
        reader = self._reader(self._DAYS, self.Daily, empty=empty)
        one = self._zip(**{"NASDAQsh20260101.txt": b"Name\n", "NASDAQsh20260102.txt": b"Name\nb\n"})
        assert reader.rows(one) == [self.Daily(dt.date(2026, 1, 2), "b")]
        _reads_as(reader.rows, self._zip(**{"NASDAQsh20260101.txt": b"Name\n"}), expected)

    def test_the_reader_s_empty_judges_the_parts_found_tables_summed_before_a_shape(self) -> None:
        class Valued(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[dt.date, Format("%Y%m%d")]
            name: Annotated[str, Label("Name")]
            year: int
            value: float

        long = fr.Long(keys=re.compile(r"\d{4}"), empty_cells="drop")
        reader = fr.Reader(Valued, fr.Csv(separator="|"), source=fr.Zip(self._DAYS, every=True), shape=long)
        # One part a header alone, the other a row whose one value is dropped: a table of a row, no long row of it.
        assert (
            reader.rows(
                self._zip(**{"NASDAQsh20260101.txt": b"Name|2001\n", "NASDAQsh20260102.txt": b"Name|2001\na|\n"})
            )
            == []
        )
        with pytest.raises(EmptyBodyError, match=r"^the body is a header and no rows$"):
            reader.rows(self._zip(**{"NASDAQsh20260101.txt": b"Name|2001\n", "NASDAQsh20260102.txt": b"Name|2001\n"}))

    def test_workbooks_are_read_in_turn_in_name_order(self) -> None:
        class Reported(msgspec.Struct, frozen=True, gc=False):
            report: int
            name: Annotated[str, Label("Name")]
            count: Annotated[int, Label("Count")]

        member = re.compile(r"(?P<report>\d{6})\.xlsx")
        body = self._zip(
            **{
                "202602.xlsx": workbook({"S": [["Name", "Count"], ["b", 2]]}),
                "202601.xlsx": workbook({"S": [["Name", "Count"], ["a", 1]]}),
            }
        )
        reader = fr.Reader(Reported, fr.Sheet(sheet="S"), source=fr.Zip(member, members=2, every=True))
        assert reader.rows(body) == [Reported(202601, "a", 1), Reported(202602, "b", 2)]

    def test_members_past_the_cap_in_all_or_that_will_not_inflate_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(re.compile(r"x\.csv"), every=True))
        for body in HOSTILE.values():
            with pytest.raises(ReadError):
                reader.frame(body)
        monkeypatch.setattr("flatread._stages._INFLATED_MAX", len(b"Name\na\n") + 1)  # each part under it
        reader = fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(re.compile(r".\.csv"), every=True))
        with pytest.raises(ReadError, match=r"^the zip's members inflate to 14 bytes in all, over 8$"):
            reader.frame(self._zip(**{"x.csv": b"Name\na\n", "y.csv": b"Name\nb\n"}))

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (
                lambda: fr.Reader(_WhereName, fr.Csv(), source=fr.Zip(re.compile(r"(?P<day>\d+)\.csv"), every=True)),
                r"^the source's groups \['day'\] name no field of _WhereName$",
            ),
            (
                lambda: fr.Reader(
                    TestAZipOfParts.Daily,
                    fr.Csv(),
                    table=fr.Trailer(re.compile(r"(?P<day>\d+)")),
                    source=fr.Zip(TestAZipOfParts._DAYS, every=True),
                ),
                r"^the fields \['day'\] are stated by the source's groups and the table finder both$",
            ),
            (
                lambda: fr.Zip(TestAZipOfParts._DAYS, bare=True, every=True),
                r"^a zip read member by member is a zip: every takes no bare$",
            ),
            (
                lambda: fr.Transcoded(["cp1252"], source=fr.Zip(TestAZipOfParts._DAYS, every=True)),
                r"^Transcoded decodes one stream, and a source read part by part opens several$",
            ),
        ],
        ids=["a group of no field", "a field the finder states", "bare", "transcoded"],
    )
    def test_a_source_the_reader_could_never_read_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()


class TestTheSheetRead:
    """``Sheet(sheet=...)``: a sheet by its name, its place, a pattern or as the one."""

    _TWO = workbook({"Data 2026": [["Name"], ["a"]], "Notes": [["Name"], ["b"]]})

    def test_a_place_reads_the_sheet_there_and_one_past_the_last_raises(self) -> None:
        found = fr.Reader(_WhereName, fr.Sheet(sheet=0), table=fr.Found(key="name"))
        assert found.rows(self._TWO) == [_WhereName("a")]
        assert fr.Reader(_WhereName, fr.Sheet(sheet=1)).rows(self._TWO) == [_WhereName("b")]
        with pytest.raises(
            UnknownLayoutError, match=r"^the workbook holds the sheets \['Data 2026', 'Notes'\], not a sheet 2"
        ):
            fr.Reader(_WhereName, fr.Sheet(sheet=2)).rows(self._TWO)

    @pytest.mark.parametrize(
        ("sheets", "expected"),
        [
            (["Data 2026"], [_WhereName("Data 2026")]),
            (
                ["Data 2026", "Notes"],
                pytest.raises(
                    UnknownLayoutError, match=r"^the workbook holds the sheets \['Data 2026', 'Notes'\], not one$"
                ),
            ),
        ],
        ids=["one", "two"],
    )
    def test_the_one_sheet_reads_and_a_workbook_of_two_raises(self, sheets: list[str], expected: object) -> None:
        body = workbook({name: [["Name"], [name]] for name in sheets})
        _reads_as(fr.Reader(_WhereName, fr.Sheet()).rows, body, expected)

    @pytest.mark.parametrize(
        ("pattern", "expected"),
        [
            (r"Data \d{4}", [_WhereName("a")]),
            (
                r"Data",
                pytest.raises(
                    UnknownLayoutError,
                    match=r"^the workbook holds the sheets \['Data 2026', 'Notes'\], not one matching 'Data'$",
                ),
            ),
            (
                r".+",
                pytest.raises(
                    UnknownLayoutError,
                    match=r"^the workbook holds the sheets \['Data 2026', 'Notes'\], not one matching '\.\+'$",
                ),
            ),
        ],
        ids=["one", "none", "several"],
    )
    def test_a_pattern_reads_the_one_sheet_it_fullmatches(self, pattern: str, expected: object) -> None:
        _reads_as(fr.Reader(_WhereName, fr.Sheet(sheet=re.compile(pattern))).rows, self._TWO, expected)

    def test_a_name_the_workbook_lacks_raises(self) -> None:
        with pytest.raises(
            UnknownLayoutError, match=r"^the workbook holds the sheets \['Data 2026', 'Notes'\], not 'X'$"
        ):
            fr.Reader(_WhereName, fr.Sheet(sheet="X")).rows(self._TWO)

    @pytest.mark.parametrize("sheet", [-1, True], ids=["below 0", "a boolean"])
    def test_a_place_below_the_first_is_refused_when_built(self, sheet: int) -> None:
        with pytest.raises(LayoutError, match=rf"^a sheet's place in its workbook counts from 0, not {sheet}$"):
            fr.Sheet(sheet=sheet)


class TestAWorkbookOfParts:
    """``Sheet(sheet=re.compile(...), every=True)``: a table a sheet a part."""

    class Yearly(msgspec.Struct, frozen=True, gc=False):
        year: int
        name: Annotated[str, Label("Name")]
        count: Annotated[int | None, Label("Count")]

    class OfASheet(msgspec.Struct, frozen=True, gc=False):
        """:class:`Yearly` as one sheet's reader reads it: the year is its name's."""

        name: Annotated[str, Label("Name")]
        count: Annotated[int | None, Label("Count")]

    _YEARS = re.compile(r"stats (?P<year>\d{4})")
    _READER = fr.Reader(Yearly, fr.Sheet(sheet=_YEARS, every=True))

    def test_every_sheet_is_read_in_workbook_order_its_group_stating_the_year(self) -> None:
        body = workbook(
            {"stats 2026": [["Name", "Count"], ["b", 2], ["c", None]], "stats 2025": [["Name", "Count"], ["a", 1]]}
        )
        expected = [self.Yearly(2026, "b", 2), self.Yearly(2026, "c", None), self.Yearly(2025, "a", 1)]
        assert self._READER.rows(body) == expected

    def test_the_workbook_opens_once_and_each_sheet_is_read_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from flatread import _excel  # noqa: PLC0415 (the workbook's opener, which Sheet loads with)

        opened = []
        opener = _excel._workbook

        def counted(body: bytes) -> object:
            opened.append(book := opener(body))
            return book

        monkeypatch.setattr(_excel, "_workbook", counted)
        body = workbook({f"stats {year}": [["Name", "Count"], ["a", year]] for year in (2024, 2025, 2026)})
        assert [row.count for row in self._READER.rows(body)] == [2024, 2025, 2026]
        assert len(opened) == 1

    def test_a_part_handed_another_workbook_reads_that_one(self) -> None:
        body = workbook({f"stats {year}": [["Name", "Count"], ["a", year]] for year in (2025, 2026)})
        other = workbook({"stats 2025": [["Name", "Count"], ["zzz", 7]]})
        _, part = next(iter(fr.Sheet(sheet=self._YEARS, every=True).each(body)))
        read = fx.frame_and_context(fr.Reader(self.OfASheet, fr.Sheet(sheet="stats 2025")), body)[1]
        assert part.grid(io.BytesIO(other), read).text.row(1) == ("zzz", "7")
        assert part.grid(io.BytesIO(body), read).text.row(1) == ("a", "2025")

    def test_a_sheet_of_another_name_raises(self) -> None:
        body = workbook({"stats 2026": [["Name", "Count"], ["b", 2]], "Notes": [["Name", "Count"]]})
        with pytest.raises(
            UnknownLayoutError,
            match=r"^the workbook holds the sheets \['stats 2026', 'Notes'\], not one or more, each matching "
            r"'stats \(\?P<year>\\\\d\{4\}\)'$",
        ):
            self._READER.rows(body)

    def test_an_error_in_the_second_sheet_names_it(self) -> None:
        body = workbook({"stats 2025": [["Name", "Count"], ["a", 1]], "stats 2026": [["Name", "Count"], ["b", "x"]]})
        with pytest.raises(ReadError, match=r"^the 'Count' cell 'x' is not a number cell: row 2$") as caught:
            self._READER.rows(body)
        assert (caught.value.row, caught.value.member) == (2, "stats 2026")

    @pytest.mark.parametrize(
        ("empty", "expected"),
        [(False, pytest.raises(EmptyBodyError, match=r"^the body is a header and no rows$")), (True, [])],
        ids=["False", "True"],
    )
    def test_a_sheet_of_no_rows_is_an_answer_and_a_table_of_none_follows_the_reader(
        self, *, empty: bool, expected: object
    ) -> None:
        reader = fr.Reader(self.Yearly, fr.Sheet(sheet=self._YEARS, every=True), empty=empty)
        one = workbook({"stats 2025": [["Name", "Count"]], "stats 2026": [["Name", "Count"], ["b", 2]]})
        assert reader.rows(one) == [self.Yearly(2026, "b", 2)]
        _reads_as(reader.rows, workbook({"stats 2025": [["Name", "Count"]]}), expected)

    def test_a_workbook_in_a_zip_and_a_finder_read_each_sheet(self) -> None:
        sheet = [["As of 2026"], ["Name", "Count"], ["a", 1]]
        body = _zipped({"stats.xlsx": workbook({"stats 2025": sheet, "stats 2026": sheet})})
        reader = fr.Reader(
            self.Yearly,
            fr.Sheet(sheet=self._YEARS, every=True),
            table=fr.Header(header_row=2),
            source=fr.Zip(re.compile(r"stats\.xlsx")),
        )
        assert reader.rows(body) == [self.Yearly(2025, "a", 1), self.Yearly(2026, "a", 1)]

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (
                lambda: fr.Reader(_WhereName, fr.Sheet(sheet=re.compile(r"(?P<year>\d+)"), every=True)),
                r"^the format's groups \['year'\] name no field of _WhereName$",
            ),
            (
                lambda: fr.Reader(
                    TestAWorkbookOfParts.Yearly,
                    fr.Sheet(sheet=TestAWorkbookOfParts._YEARS, every=True),
                    table=fr.Titled([re.compile(r"(?P<year>\d+)")]),
                ),
                r"^the fields \['year'\] are stated by the format's groups and the table finder both$",
            ),
            (
                lambda: fr.Reader(
                    _WhereName,
                    fr.Sheet(sheet=re.compile(r".+"), every=True),
                    source=fr.Zip(re.compile(r".+\.xlsx"), every=True),
                ),
                r"^a reader reads a table in parts by its source or by its format, not both$",
            ),
        ],
        ids=["a group of no field", "a field the finder states", "a source in parts too"],
    )
    def test_a_workbook_the_reader_could_never_read_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()

    @pytest.mark.parametrize("sheet", [None, "stats 2026", 0], ids=["none", "a name", "a place"])
    def test_every_with_a_sheet_that_is_no_pattern_is_refused_when_built(self, sheet: str | int | None) -> None:
        with pytest.raises(LayoutError, match=r"^a workbook read sheet by sheet names its sheets by a pattern, not"):
            fr.Sheet(sheet=sheet, every=True)


def _record(kind: int, body: bytes) -> bytes:
    """Return a BIFF record: its kind and length, then *body*."""
    return struct.pack("<HH", kind, len(body)) + body


def _at(row: int, column: int, xf: int = 0) -> bytes:
    """Return a BIFF3 cell record's opening: its row, column and format (XF 1 a date's)."""
    return struct.pack("<HHH", row, column, xf)


def _label(row: int, column: int, text: str) -> bytes:
    return _record(0x0204, _at(row, column) + struct.pack("<H", len(text)) + text.encode("latin-1"))


def _number(row: int, column: int, number: float, xf: int = 0) -> bytes:
    return _record(0x0203, _at(row, column, xf) + struct.pack("<d", number))


def _boolerr(row: int, column: int, value: int, *, error: bool) -> bytes:
    return _record(0x0205, _at(row, column) + bytes([value, error]))


def _biff3(*cells: bytes) -> bytes:
    """Return a BIFF3 worksheet of *cells*: its BOF, a general format and a date's, an XF of each, then its end."""
    formats = b"".join(_record(0x001E, bytes([len(f)]) + f.encode()) for f in ("General", "mm/dd/yyyy"))
    xfs = b"".join(_record(0x0243, bytes([0, f]) + bytes(10)) for f in (0, 1))
    return _record(0x0209, struct.pack("<HHH", 0, 0x10, 0)) + formats + xfs + b"".join(cells) + _record(0x000A, b"")


#: A sheet from column B (A is empty): a date, a boolean, an error, a whole number and a fraction, then ``#N/A``. Its
#: error cells, ``#DIV/0!`` and ``#N/A``, are refused but where a word for none names them.
_BIFF3 = _biff3(
    *(_label(0, column, label) for column, label in enumerate(["When", "Flag", "Error", "Whole", "Part"], 1)),
    _number(1, 1, 37803.0, xf=1),
    _boolerr(1, 2, 1, error=False),
    _boolerr(1, 3, 0x07, error=True),
    _number(1, 4, 4.0),
    _number(1, 5, 0.1),
    _label(2, 1, "2003-07-02"),
    _boolerr(2, 2, 0, error=False),
    _boolerr(2, 3, 0x2A, error=True),
    _number(2, 4, -3.0),
    _label(2, 5, "  "),
)


class TestABiffWorkbook:
    """A BIFF3 or BIFF4 workbook, which calamine cannot open: ``Sheet`` reads it by xlrd."""

    class AsText(msgspec.Struct, frozen=True, gc=False):
        """A BIFF3 sheet's row, each date, boolean and number cell read as its text, and each error cell as none."""

        when: Annotated[str, Label("When"), AsWritten()]
        flag: Annotated[str, Label("Flag"), AsWritten()]
        error: Annotated[str | None, Label("Error")]
        whole: Annotated[str, Label("Whole"), AsWritten()]
        part: Annotated[str | None, Label("Part"), AsWritten()]

    class Typed(msgspec.Struct, frozen=True, gc=False):
        when: Annotated[dt.date, Label("When")]
        flag: Annotated[bool, Label("Flag")]
        error: Annotated[str | None, Label("Error")]
        whole: Annotated[int, Label("Whole")]
        part: Annotated[float | None, Label("Part")]

    @staticmethod
    def _biff(version: int = 3) -> bytes:

        # A BIFF4 worksheet opens with BOF 0x0409, its records a BIFF3's for these cells.
        return _BIFF3 if version == 3 else (0x0409).to_bytes(2, "little") + _BIFF3[2:]

    @pytest.mark.parametrize("version", [3, 4])
    def test_each_cell_reads_as_its_text(self, version: int) -> None:
        reader = fr.Reader(self.AsText, fr.Sheet(), table=fr.Cut(), null_values=["#DIV/0!", "#N/A"])
        assert reader.rows(self._biff(version)) == [
            self.AsText("2003-07-01 00:00:00", "true", None, "4", "0.1"),
            self.AsText("2003-07-02", "false", None, "-3", "  "),  # a cell of spaces as written
        ]

    def test_each_cell_is_of_the_kind_xlrd_reads(self) -> None:
        reader = fr.Reader(self.Typed, fr.Sheet(sheet=0), null_values=["#DIV/0!", "#N/A"])
        assert reader.rows(self._biff()) == [
            self.Typed(dt.date(2003, 7, 1), flag=True, error=None, whole=4, part=0.1),
            self.Typed(dt.date(2003, 7, 2), flag=False, error=None, whole=-3, part=None),
        ]
        # An error cell no word for none names is refused, as an .xlsx's is.
        with pytest.raises(ReadError, match=r"^the cell D2 holds the error #DIV/0!, which is no value"):
            fr.Reader(self.Typed, fr.Sheet(sheet=0), null_values=["#N/A"]).rows(self._biff())

        numbered = _biff3(_label(0, 0, "Flag"), _number(1, 0, 1.0))
        with pytest.raises(ReadError, match=r"'Flag' cell '1' is not a boolean or text cell: row 2"):
            fr.Reader(msgspec.defstruct("Flagged", [("flag", Annotated[bool, Label("Flag")])]), fr.Sheet()).rows(
                numbered
            )

    @pytest.mark.parametrize(
        ("kept", "sheet", "error", "words"),
        [
            pytest.param(
                slice(-7),
                None,
                ReadError,
                r"^the body is not a readable BIFF3 or BIFF4 workbook: ",  # then xlrd's error, its version's words
                id="cut",
            ),
            pytest.param(
                slice(None),
                "Other",
                UnknownLayoutError,
                r"^the workbook holds the sheets \['Sheet 1'\], not 'Other'$",
                id="no-sheet",
            ),
        ],
    )
    def test_a_body_xlrd_cannot_read_raises(
        self, kept: slice, sheet: str | None, error: type[ReadError], words: str
    ) -> None:
        with pytest.raises(error, match=words):
            fr.Reader(self.AsText, fr.Sheet(sheet=sheet), table=fr.Cut()).rows(self._biff()[kept])

    def test_a_zip_of_workbooks_reads_each_by_its_own_library(self) -> None:
        class Reported(msgspec.Struct, frozen=True, gc=False):
            report: int
            when: Annotated[dt.date, Label("When")]
            whole: Annotated[int, Label("Whole")]

        new = workbook(
            {"Sheet1": [["When", "Flag", "Error", "Whole"], [dt.date(2004, 1, 2), True, None, 5]], "Empty": []}
        )
        body = _zipped({"200307.xls": self._biff(4), "200401.xlsx": new})
        reader = fr.Reader(
            Reported,
            fr.Sheet(sheet=0),
            table=fr.Beside(at=[0, 3]),
            source=fr.Zip(re.compile(r"(?P<report>\d{6})\.xlsx?"), every=True),
            null_values=["#DIV/0!", "#N/A"],
        )
        assert reader.rows(body) == [
            Reported(200307, dt.date(2003, 7, 1), 4),
            Reported(200307, dt.date(2003, 7, 2), -3),
            Reported(200401, dt.date(2004, 1, 2), 5),
        ]

    def test_its_sheets_are_read_in_parts(self) -> None:
        nulls = ["#DIV/0!", "#N/A"]
        reader = fr.Reader(self.Typed, fr.Sheet(sheet=re.compile(r"Sheet \d"), every=True), null_values=nulls)
        assert reader.rows(self._biff()) == fr.Reader(self.Typed, fr.Sheet(), null_values=nulls).rows(self._biff())

    def test_a_sheet_of_no_cells_is_empty(self) -> None:

        with pytest.raises(EmptyBodyError, match=r"^the body is empty$"):
            fr.Reader(_WhereName, fr.Sheet()).rows(_biff3())


class TestASheetsBlankRows:
    """``Sheet(blank_rows=...)``: an empty row inside a table refused, dropped or kept."""

    class Day(msgspec.Struct, frozen=True, gc=False):
        row: Annotated[int, fr.Numbered(of="file")]
        day: Annotated[dt.date | None, Label("Date")]
        close: Annotated[float | None, Label("Close")]

    _BODY = workbook(
        {
            "S": [
                ["Disclaimer"],
                ["Date", "Close"],
                [dt.date(1999, 12, 31), 24.6],
                [None, None],
                [dt.date(2000, 1, 3), 2],
            ]
        }
    )

    @pytest.mark.parametrize(
        ("blank_rows", "expected"),
        [
            ("refuse", pytest.raises(ReadError, match=r"^row 4 is empty, and a table's rows run to its end$")),
            ("drop", [Day(3, dt.date(1999, 12, 31), 24.6), Day(5, dt.date(2000, 1, 3), 2.0)]),
            ("keep", [Day(3, dt.date(1999, 12, 31), 24.6), Day(4, None, None), Day(5, dt.date(2000, 1, 3), 2.0)]),
        ],
        ids=["refuse", "drop", "keep"],
    )
    def test_a_blank_row_is_refused_dropped_or_kept(
        self, blank_rows: Literal["refuse", "drop", "keep"], expected: object
    ) -> None:
        reader = fr.Reader(self.Day, fr.Sheet(blank_rows=blank_rows), table=fr.Header(header_row=2))
        _reads_as(reader.rows, self._BODY, expected)

    @pytest.mark.parametrize(
        ("blank_rows", "terms", "found"),
        [
            (
                "refuse",
                pytest.raises(ReadError, match=r"^row 2 is empty, and a table's rows run to its end$"),
                pytest.raises(ReadError, match=r"^row 5 is empty, and a table's rows run to its end$"),
            ),
            (
                "drop",
                [_WhereName("A note"), _WhereName("Name"), _WhereName("a"), _WhereName("b")],
                [_WhereName("a"), _WhereName("b")],
            ),
        ],
        ids=["refuse", "drop"],
    )
    def test_a_headerless_or_preamble_table_holds_its_sheet_s_rule(
        self, blank_rows: Literal["refuse", "drop"], terms: object, found: object
    ) -> None:
        body = workbook({"S": [["A note"], [None], ["Name"], ["a"], [None], ["b"]]})
        sheet = fr.Sheet(blank_rows=blank_rows)
        _reads_as(fr.Reader(_WhereName, sheet, table=fr.Headerless()).rows, body, terms)
        _reads_as(fr.Reader(_WhereName, sheet, table=fr.Preamble()).rows, body, found)

    def test_a_rule_of_another_word_is_refused_when_built(self) -> None:
        skip: typing.Any = "skip"
        with pytest.raises(LayoutError, match=r"^a sheet's blank row is refused, dropped or kept, not 'skip'$"):
            fr.Sheet(blank_rows=skip)


class TestAStrippedHeader:
    """``Header(strip=True)``: a header's cells read stripped of their whitespace."""

    class Rate(msgspec.Struct, frozen=True, gc=False):
        day: Annotated[dt.date, Label("Date")]
        rate: Annotated[float, Label("Rate")]

    _BODY = workbook({"S": [["  Date", "Rate  "], [dt.date(2026, 1, 2), 4.5]]})

    @pytest.mark.parametrize(
        ("strip", "expected"),
        [
            (
                False,
                pytest.raises(
                    UnknownLayoutError, match=r"^the header \['  Date', 'Rate  '\] is not \['Date', 'Rate'\]$"
                ),
            ),
            (True, [Rate(dt.date(2026, 1, 2), 4.5)]),
        ],
        ids=["False", "True"],
    )
    def test_a_padded_heading_reads_stripped_and_raises_unstripped(self, *, strip: bool, expected: object) -> None:
        _reads_as(fr.Reader(self.Rate, fr.Sheet(), table=fr.Header(strip=strip)).rows, self._BODY, expected)

    def test_a_long_table_s_keys_are_its_stripped_headings(self) -> None:
        class Regional(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[dt.date, Label("Date")]
            region: str
            value: float | None

        body = workbook({"S": [["Date ", " East", "West "], [dt.date(2026, 1, 2), 1, 2]]})
        long = fr.Long(keys=re.compile(r".+", re.DOTALL))
        reader = fr.Reader(Regional, fr.Sheet(), table=fr.Header(strip=True), shape=long)
        expected = [Regional(dt.date(2026, 1, 2), "East", 1.0), Regional(dt.date(2026, 1, 2), "West", 2.0)]
        assert reader.rows(body) == expected

    def test_a_csv_s_header_is_stripped_too(self) -> None:
        assert fr.Reader(_WhereName, fr.Csv(), table=fr.Header(strip=True)).rows(b" Name \na\n") == [_WhereName("a")]

    class Counted(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("Name")]
        count: Annotated[int, Label("Count")]

    @pytest.mark.parametrize(
        ("finder", "body"),
        [
            (fr.Preamble(strip=True), b"Report\n Name ,Count\na,1\n"),
            (fr.Noted(strip=True), b" Name ,Count\na,1\nSource: x\n"),
            (fr.Titled([re.compile("Report")], strip=True), b"Report\n Name ,Count\na,1\n"),
            (fr.Cut(strip=True), b" Name ,Count\na,1\n"),
            (fr.Found(key="name", strip=True), b"Report\n Name ,Count\na,1\n"),
        ],
        ids=["Preamble", "Noted", "Titled", "Cut", "Found"],
    )
    def test_every_finder_that_reads_a_header_row_strips_it(
        self, finder: fr.Preamble | fr.Noted | fr.Titled | fr.Cut | fr.Found, body: bytes
    ) -> None:
        assert fr.Reader(self.Counted, fr.Csv(), table=finder).rows(body) == [self.Counted("a", 1)]
        with pytest.raises(UnknownLayoutError):  # the header as written, " Name ", is not the label
            fr.Reader(self.Counted, fr.Csv(), table=dataclasses.replace(finder, strip=False)).rows(body)


class TestAHeaderlessTableBelowRows:
    """``Headerless(skip=n)``: a table of rows alone below *n* rows unread."""

    class Ticker(msgspec.Struct, frozen=True, gc=False):
        code: str
        name: str | None

    @pytest.mark.parametrize("skip", [0, 1, 3])
    def test_the_rows_below_the_skipped_are_read(self, skip: int) -> None:
        body = workbook({"S": [["Code", "Name"], ["GDP", "Output"], ["CPI", None]]})
        reader = fr.Reader(self.Ticker, fr.Sheet(), table=fr.Headerless(skip=skip), empty=True)
        rows = [self.Ticker("Code", "Name"), self.Ticker("GDP", "Output"), self.Ticker("CPI", None)][skip:]
        assert reader.rows(body) == rows

    def test_an_error_names_the_file_s_row(self) -> None:
        reader = fr.Reader(_Spanned, fr.Fixed(), table=fr.Headerless(skip=1))
        with pytest.raises(ReadError, match=r"row 3$") as caught:
            reader.rows(_SPANNED_HEADER + _SPANNED_ROWS.replace(b"ABCD     7", b"ABCD     x"))
        assert caught.value.row == 3

    def test_a_grid_narrower_than_the_table_holds_no_row_of_it(self) -> None:
        """A one-cell line skipped leaves a grid of one column, below a table of two: no rows, or a blank one kept."""
        reader = fr.Reader(self.Ticker, fr.Csv(), table=fr.Headerless(skip=1), empty=True)
        assert reader.rows(b"Codes\n") == []
        kept = fr.Reader(self.Ticker, fr.Csv(blank_rows="keep"), table=fr.Headerless(skip=1), empty=True)
        with pytest.raises(ReadError, match=r"^the \['code'\] columns have an empty cell, .*: row 2$"):  # no values
            kept.rows(b"Codes\n\n")

    def test_a_count_below_none_is_refused_when_built(self) -> None:
        with pytest.raises(LayoutError, match=r"^a headerless table skips no rows or some above it, not -1$"):
            fr.Headerless(skip=-1)


class TestANumberTextField:
    """``NumberText()``: a number field whose cells a sheet may store as text."""

    class Day(msgspec.Struct, frozen=True, gc=False):
        open: Annotated[float, Label("Open")]
        close: Annotated[float | None, Label("Close"), NumberText()]
        volume: Annotated[int | None, Label("Volume"), NumberText()] = None

    def test_its_text_cells_are_their_numbers_beside_its_number_cells(self) -> None:
        body = workbook({"S": [["Open", "Close", "Volume"], [24.5, "32.5", "1200"], [25.0, 26.25, 7]]})
        assert fr.Reader(self.Day, fr.Sheet()).rows(body) == [self.Day(24.5, 32.5, 1200), self.Day(25.0, 26.25, 7)]

    def test_another_number_field_s_text_cell_is_refused(self) -> None:
        with pytest.raises(ReadError, match=r"^the 'Open' cell '24\.5' is not a number cell: row 2$"):
            fr.Reader(self.Day, fr.Sheet()).rows(workbook({"S": [["Open", "Close", "Volume"], ["24.5", 32.5, 1]]}))

    @pytest.mark.parametrize(
        ("cell", "words"),
        [
            ("1e3", r"^the 'Close' cell '1e3' is not a number: row 2$"),
            ("32.5x", r"^the 'Close' cell '32\.5x' is not a number: row 2$"),
        ],
        ids=["1e3", "32.5x"],
    )
    def test_a_text_cell_that_is_no_number_is_refused(self, cell: str, words: str) -> None:
        with pytest.raises(ReadError, match=words):
            fr.Reader(self.Day, fr.Sheet()).rows(workbook({"S": [["Open", "Close", "Volume"], [24.5, cell, 1]]}))

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (
                lambda: fr.Reader(
                    msgspec.defstruct("Coded", [("code", Annotated[str, NumberText()])], frozen=True), fr.Sheet()
                ),
                r"^the field 'code' is no int or float, so it takes no NumberText$",
            ),
            (
                lambda: fr.Reader(TestANumberTextField.Day, fr.Csv()),
                r"^the fields \['close', 'volume'\] are NumberText, whose cells only a sheet stores$",
            ),
        ],
        ids=["no number", "no sheet"],
    )
    def test_a_field_no_sheet_reads_so_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()


class _Stub(msgspec.Struct, frozen=True, gc=False):
    stub: Annotated[str, Label("STUB_1")]
    column: int
    heading: str
    value: float | None


_DASH = chr(0x2013)  # an en dash, the WPSR's no value


_WPSR = (
    f'"STUB_1","Week"," Difference ","Difference"\r\n'
    f'"Crude"," 1,234.5 ","{_DASH}","-12"\r\n'
    f'"Café","7","{_DASH} {_DASH}"," 1,000 "\r\n'
    f'"STUB_1","Year"\r\n"Total","5"\r\n'
).encode("cp1252") + bytes([0x1A])


class TestASectionedFile:
    """``Sectioned(pattern, at=..., count=...)``: one table of a file of several."""

    _STUB = re.compile(r'"?STUB_1"?,.*')

    @classmethod
    def _wpsr(cls, at: int, count: int = 2, pattern: re.Pattern[str] | None = None) -> fr.Reader[_Stub]:
        """Return the reader of EIA's table *at*."""
        long = fr.Long(
            keys=re.compile(r"(?!STUB_)\s*(?P<heading>.*?)\s*", re.DOTALL),
            key_count=2,
            repeats=True,
            empty_cells="drop",
        )
        return fr.Reader(
            _Stub,
            fr.Csv(final_line_ending=True),
            source=fr.Transcoded(["cp1252"], eof=b"\x1a"),
            table=fr.Sectioned(cls._STUB if pattern is None else pattern, at=at, count=count),
            shape=long,
            cells=[fr.Padded(), fr.Thousands()],
            null_values=[_DASH, f"{_DASH} {_DASH}"],
        )

    @pytest.mark.parametrize(
        ("at", "expected"),
        [
            (
                0,
                [
                    _Stub("Crude", 1, "Week", 1234.5),
                    _Stub("Crude", 3, "Difference", -12.0),
                    _Stub("Café", 1, "Week", 7.0),
                    _Stub("Café", 3, "Difference", 1000.0),
                ],
            ),
            (1, [_Stub("Total", 1, "Year", 5.0)]),
        ],
    )
    def test_each_of_eia_s_tables_is_read(self, at: int, expected: list[_Stub]) -> None:
        assert self._wpsr(at).rows(_WPSR) == expected

    def test_a_row_keeps_its_number_in_the_file(self) -> None:
        body = _WPSR.replace(b'"Total","5"', b'"Total","x"')
        with pytest.raises(ReadError, match=r"^the 'value' cell 'x' is not a number: row 5$") as caught:
            self._wpsr(1).rows(body)
        assert caught.value.row == 5

        class Line(msgspec.Struct, frozen=True, gc=False):
            row: Annotated[int, fr.Numbered(of="file")]
            name: Annotated[str, Label("LINE")]

        reader = fr.Reader(Line, fr.Csv(), table=fr.Sectioned(re.compile("LINE$"), at=1, count=2))
        assert reader.rows(b"LINE\na\nLINE\nb\nc\n") == [Line(4, "b"), Line(5, "c")]

    @pytest.mark.parametrize(
        ("body", "count", "words"),
        [
            (_WPSR, 3, r"2 tables, at rows \[1, 4\], not 3"),
            (_WPSR.split(b'"STUB_1","Year"')[0], 2, r"1 table, at rows \[1\], not 2"),
            (b"junk\r\n" + _WPSR, 2, r"2 tables, at rows \[2, 5\], not 2"),
        ],
        ids=["another count", "one table of two", "a line above the first"],
    )
    def test_a_body_of_another_count_or_not_opening_with_a_table_is_refused(
        self, body: bytes, count: int, words: str
    ) -> None:
        with pytest.raises(UnknownLayoutError, match=rf"^the body has {words} from its first row$"):
            self._wpsr(0, count).rows(body)

    def test_a_pattern_matching_no_row_finds_no_table(self) -> None:
        with pytest.raises(
            UnknownLayoutError, match=r"^the body has 0 tables, at rows \[\], not 2 from its first row$"
        ):
            self._wpsr(0, pattern=re.compile("NOPE")).rows(_WPSR)

    def test_a_line_in_a_quoted_cell_or_a_byte_order_mark_opens_no_table(self) -> None:
        reader = fr.Reader(_WhereName, fr.Csv(), table=fr.Sectioned(re.compile("Name$"), at=1, count=2))
        for body in (b'Name\n"a\nName\n"\nName\nb\n', b"\xef\xbb\xbfName\na\nName\nb\n"):
            assert reader.rows(body) == [_WhereName("b")]

    def test_a_sheet_s_tables_are_found_by_their_rows_text(self) -> None:
        body = workbook({"S": [["Name"], ["a"], ["Name"], ["b"], [None], ["c"]]})
        reader = fr.Reader(_WhereName, fr.Sheet(), table=fr.Sectioned(re.compile("Name$"), at=1, count=2))
        with pytest.raises(ReadError, match=r"^row 5 is empty, and a table's rows run to its end$"):
            reader.rows(body)
        assert reader.rows(workbook({"S": [["Name"], ["a"], ["Name"], ["b"]]})) == [_WhereName("b")]

    def test_a_table_s_own_finder_states_and_vouches_for_it(self) -> None:
        trailer = fr.Trailer(re.compile(r"as of (?P<stamp>\d{8})"))
        sectioned = fr.Sectioned(re.compile("symbol$"), at=1, count=2, table=trailer)
        assert (sectioned.stated, sectioned.vouches) == (frozenset({"stamp"}), True)
        reader = fr.Reader(_Stamped, fr.Csv(), table=sectioned)
        assert reader.rows(b"symbol\nACME\nas of 20261116\nsymbol\nBETA\nas of 20261117\n") == [
            _Stamped("BETA", dt.date(2026, 11, 17))
        ]
        assert reader.rows(b"symbol\nACME\nas of 20261116\nsymbol\nas of 20261117\n") == []

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (lambda: fr.Sectioned(re.compile("x"), at=2, count=2), r"^the file's 2 tables have no table 2$"),
            (lambda: fr.Sectioned(re.compile("x"), at=-1), r"^the file's 1 tables have no table -1$"),
            (
                lambda: fr.Sectioned(re.compile(rb"x")),  # ty: ignore[invalid-argument-type] (a pattern of bytes, refused)
                r"^a table's header line is matched by a regex compiled from str, not re\.compile\(b'x'\)$",
            ),
        ],
        ids=["past its count", "below 0", "of bytes"],
    )
    def test_a_table_the_file_has_not_or_a_pattern_of_bytes_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()


class TestASpilledField:
    """``Spilled()``: an unquoted file's text field that may hold its separator."""

    class Spills(msgspec.Struct, frozen=True, gc=False):
        id: Annotated[int, Label("ID")]
        name: Annotated[str, Label("NAME"), fr.Spilled()]
        value: Annotated[float, Label("VALUE")]

    class Noted(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("NAME")]
        value: Annotated[float, Label("VALUE")]
        note: Annotated[str, Label("NOTE"), fr.Spilled()]

    _PIPED = fr.Csv(separator="|", quote=None)
    _COUNT = re.compile(r"Trailer record count (?P<count>\d+)")

    def test_a_wide_row_holds_its_surplus_in_the_field(self) -> None:
        body = b"ID|NAME|VALUE\n1|BAM| ENTMT INC|1.5\n2|PLAIN|2.5\n3|A|B|C|3.5\n4||B|4.5\n"
        expected = [
            self.Spills(1, "BAM| ENTMT INC", 1.5),
            self.Spills(2, "PLAIN", 2.5),
            self.Spills(3, "A|B|C", 3.5),
            self.Spills(4, "|B", 4.5),
        ]
        assert fr.Reader(self.Spills, self._PIPED).rows(body) == expected

    def test_the_last_field_spills_and_crlf_lines_read(self) -> None:
        body = b"NAME|VALUE|NOTE\r\na|1.5|x|y|z\r\nb|2.5|w\r\n"
        expected = [self.Noted("a", 1.5, "x|y|z"), self.Noted("b", 2.5, "w")]
        assert fr.Reader(self.Noted, self._PIPED).rows(body) == expected

    def test_a_header_in_another_order_spills_by_its_own_place_of_the_label(self) -> None:
        body = b"NAME|ID|VALUE\nBAM| X|7|1.5\nPLAIN|8|2.5\n"
        named = fr.Reader(self.Spills, self._PIPED, table=fr.Header(header=fr.Named()))
        expected = [self.Spills(7, "BAM| X", 1.5), self.Spills(8, "PLAIN", 2.5)]
        assert named.rows(body) == expected
        with pytest.raises(UnknownLayoutError, match=r"^the header \['NAME', 'ID', 'VALUE'\] is not \['ID',"):
            fr.Reader(self.Spills, self._PIPED).rows(body)  # Header reads the struct's order

    @pytest.mark.parametrize(
        ("body", "error", "words"),
        [
            (b"ID|NAME|VALUE\n1|BAM|1.5\n2|BAM\n", RaggedRowError, r"^row 3 has 2 fields, not the header's 3$"),
            (
                b"ID|VALUE\n1|1.5\n",
                UnknownLayoutError,
                r"^the header \['ID', 'VALUE'\] is not \['ID', 'NAME', 'VALUE'\]$",
            ),
        ],
        ids=["a narrow row", "a header without the label"],
    )
    def test_a_narrow_row_or_a_header_without_the_label_is_refused(
        self, body: bytes, error: type[ReadError], words: str
    ) -> None:
        with pytest.raises(error, match=words):
            fr.Reader(self.Spills, self._PIPED).rows(body)

    class Titled(msgspec.Struct, frozen=True, gc=False):
        id: Annotated[int, Label("ID")]
        name: Annotated[str, Label("NAME", alternatives=("TITLE",)), fr.Spilled()]
        value: Annotated[float, Label("VALUE")]

    class Optional(msgspec.Struct, frozen=True, gc=False):
        id: Annotated[int, Label("ID")]
        name: Annotated[str | None, Label("NAME"), fr.Spilled()]
        value: Annotated[float, Label("VALUE")]

    def test_its_column_is_found_as_the_header_rule_finds_it(self) -> None:
        by_name = fr.Header(header=fr.Named())
        alternative = fr.Reader(self.Titled, self._PIPED, table=by_name)
        assert alternative.rows(b"ID|TITLE|VALUE\n1|A|1.5\n2|B|C|2.5\n") == [
            self.Titled(1, "A", 1.5),
            self.Titled(2, "B|C", 2.5),
        ]
        folded = fr.Reader(self.Spills, self._PIPED, table=fr.Header(header=fr.Named(heading=str.upper)))
        assert folded.rows(b"id|name|value\n1|B|C|2.5\n") == [self.Spills(1, "B|C", 2.5)]

    def test_a_header_its_rule_reads_without_the_column_is_read_where_no_line_is_wide(self) -> None:
        reader = fr.Reader(self.Optional, self._PIPED, table=fr.Header(header=fr.Named()))
        assert reader.rows(b"VALUE|ID\n1.5|1\n") == [self.Optional(1, None, 1.5)]
        with pytest.raises(
            UnknownLayoutError, match=r"^row 2 is wider than the header \['VALUE', 'ID'\], which has no"
        ):
            reader.rows(b"VALUE|ID\n1.5|1|x\n")

    def test_a_finder_s_own_lines_without_their_separator_is_refused_on_a_wide_line(self) -> None:
        @dataclasses.dataclass(frozen=True)
        class Commented:
            """A finder of one's own that drops ``#`` lines, rebuilding its grid without the separator."""

            stated: typing.ClassVar[frozenset[str]] = frozenset()
            vouches: typing.ClassVar[bool] = False
            spills: typing.ClassVar[bool] = True

            def find(self, grid: fx.Grid, read: fx.ReadContext) -> fx.Table:
                assert isinstance(grid, fx.Lines)
                kept = ~grid.raw.str.starts_with("#")
                lines = fx.Lines(
                    grid.cells.filter(kept), grid.widths.filter(kept), grid.raw.filter(kept), grid.numbers.filter(kept)
                )
                return fr.Header().find(lines, read)

        reader = fr.Reader(self.Spills, self._PIPED, table=Commented())
        assert reader.rows(b"#c\nID|NAME|VALUE\n1|A|1.5\n") == [self.Spills(1, "A", 1.5)]
        with pytest.raises(LayoutError, match=r"^the grid holds no separator to join a wide line's cells back by"):
            reader.rows(b"#c\nID|NAME|VALUE\n1|A|B|1.5\n")

    def test_a_body_holding_the_ascii_information_separators_reads(self) -> None:
        body = b"ID|NAME|VALUE\n1|A\x1f\x1e\x1d\x1cB|C|1.5\n"
        assert fr.Reader(self.Spills, self._PIPED).rows(body) == [self.Spills(1, "A\x1f\x1e\x1d\x1cB|C", 1.5)]

    def test_a_trailer_s_table_spills(self) -> None:
        body = b"ID|NAME|VALUE\n1|BAM| ENTMT INC|1.5\n2|PLAIN|2.5\nTrailer record count 2\n"
        reader = fr.Reader(self.Spills, self._PIPED, table=fr.Trailer(self._COUNT))
        expected = [self.Spills(1, "BAM| ENTMT INC", 1.5), self.Spills(2, "PLAIN", 2.5)]
        assert reader.rows(body) == expected

    @pytest.mark.parametrize(
        ("table", "body"),
        [
            (fr.Preamble(), b"Fails\n\nID|NAME|VALUE\n1|A|B|1.5\n"),
            (fr.Titled([re.compile("Fails")]), b"Fails\nID|NAME|VALUE\n1|A|B|1.5\n"),
            (fr.Noted(), b"ID|NAME|VALUE\n1|A|B|1.5\nSource: SEC\n"),
            (fr.Given({"id": "1"}), b"NAME|VALUE\nA|B|1.5\n"),
            (
                fr.Sectioned(re.compile(r"ID\|NAME\|VALUE"), at=1, count=2),
                b"ID|NAME|VALUE\n0|Z|0\nID|NAME|VALUE\n1|A|B|1.5\n",
            ),
        ],
        ids=["Preamble", "Titled", "Noted", "Given", "Sectioned"],
    )
    def test_every_finder_cutting_a_table_below_its_header_line_spills_a_wide_row(
        self, table: fx.TableFinder, body: bytes
    ) -> None:
        assert fr.Reader(self.Spills, self._PIPED, table=table).rows(body) == [self.Spills(1, "A|B", 1.5)]

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (
                lambda: msgspec.defstruct(
                    "Two", [("a", Annotated[str, fr.Spilled()]), ("b", Annotated[str, fr.Spilled()])]
                ),
                r"^the fields \['a', 'b'\] are Spilled, and a wide row's surplus cells spill into one field$",
            ),
            (
                lambda: msgspec.defstruct("Count", [("a", Annotated[int, fr.Spilled()])]),
                r"^the field 'a' is no text, so it takes no Spilled$",
            ),
            (
                lambda: msgspec.defstruct("Celled", [("a", Annotated[str, At("A1"), fr.Spilled()])]),
                r"^the field 'a' is a Cell's, one cell for every row, so no row spills into it$",
            ),
            (
                lambda: msgspec.defstruct("Counted", [("a", Annotated[int, fr.Numbered(of="file"), fr.Spilled()])]),
                r"^the field 'a' is Numbered, so no cell holds it and it takes no Spilled$",
            ),
        ],
        ids=["two fields", "no text", "a Cell", "Numbered"],
    )
    def test_a_struct_whose_rows_cannot_spill_so_is_refused_when_built(
        self, build: typing.Callable[[], type[msgspec.Struct]], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            fr.Reader(build(), self._PIPED)

    @pytest.mark.parametrize(
        ("keywords", "words"),
        [
            (
                {"format": fr.Csv(separator="|")},
                r"which only a Csv that quotes nothing \(quote=None\) reads, not Csv\(",
            ),
            ({"format": fr.Sheet()}, r"which only a Csv that quotes nothing \(quote=None\) reads, not Sheet\("),
            ({"table": fr.Given({"name": "x"})}, r"and a stage states it, so no row spills into it$"),
            ({"table": fr.Trailer(re.compile(r"(?P<name>.+)"))}, r"and a stage states it, so no row spills into it$"),
            ({"source": fr.Zip(re.compile(r"(?P<name>.+)\.csv"), every=True)}, r"and a stage states it, so no row"),
            ({"table": fr.Headerless()}, r"only a table below its header line reads .*, not Headerless\("),
            ({"table": fr.Cut()}, r"only a table below its header line reads .*, not Cut\("),
            ({"table": fr.Found(key="id")}, r"only a table below its header line reads .*, not Found\("),
            (
                {"table": fr.Trailer(re.compile("END"), table=fr.Headerless())},
                r"only a table below its header line reads .*, not Trailer\(",
            ),
            (
                {"table": fr.Given({}, table=fr.Headerless())},
                r"only a table below its header line reads .*, not Given\(",
            ),
            (
                {"table": fr.Sectioned(re.compile("ID"), table=fr.Cut())},
                r"below its header line reads .*, not Sectioned\(",
            ),
        ],
        ids=[
            "a quoted Csv",
            "a sheet",
            "given",
            "a trailer's group",
            "a part's name",
            "Headerless",
            "Cut",
            "Found",
            "Trailer over Headerless",
            "Given over Headerless",
            "Sectioned over Cut",
        ],
    )
    def test_a_stage_that_cannot_spill_a_wide_row_is_refused_when_built(
        self, keywords: dict[str, typing.Any], words: str
    ) -> None:
        stages: dict[str, typing.Any] = {"format": self._PIPED, **keywords}
        with pytest.raises(LayoutError, match=rf"^the field 'name' is Spilled, .*{words}"):
            fr.Reader(self.Spills, stages.pop("format"), **stages)


class TestAnSdmxDataSetsSeries:
    """``Sdmx(rows="series")``: a data set's series, a row each.

    A series' attributes are its fields, and a field marked ``Annotation(type)`` the text of its annotation of the type.
    """

    class Series(msgspec.Struct, frozen=True, gc=False):
        """A series: its ``title`` is the text of its ``Title`` annotation."""

        series_name: str
        freq: str
        title: Annotated[str, fr.Annotation("Title")]

    _SERIES: typing.ClassVar = fr.Reader(Series, dataclasses.replace(_SDMX_FORMAT, rows="series"))

    def test_each_series_is_a_row_of_its_attributes_and_its_annotations_texts(self) -> None:
        body = sdmx.message(sdmx.one(b"S1", sdmx.TWO), sdmx.one(b"S2", b""))
        assert self._SERIES.rows(body) == [self.Series("S1", "M", "T"), self.Series("S2", "M", "T")]

    class Released(msgspec.Struct, frozen=True, gc=False):
        series_name: str
        freq: str
        title: Annotated[str, fr.Annotation("Title")]
        release: str

    def test_a_field_a_stage_states_is_no_series_attribute(self) -> None:
        series = dataclasses.replace(_SDMX_FORMAT, rows="series")
        body = sdmx.message(sdmx.one(b"S1", sdmx.TWO))
        given = fr.Reader(self.Released, series, table=fr.Given({"release": "H15"}))
        assert given.rows(body) == [self.Released("S1", "M", "T", "H15")]
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as archive:
            archive.writestr(_member("G19.xml"), body)
        parts = fr.Reader(self.Released, series, source=fr.Zip(re.compile(r"(?P<release>\w+)\.xml"), every=True))
        assert parts.rows(zipped.getvalue()) == [self.Released("S1", "M", "T", "G19")]

    def test_a_shape_of_observations_over_series_is_refused_when_built(self) -> None:
        series = dataclasses.replace(_SDMX_FORMAT, rows="series")
        shape = fr.Observations(statuses=["A"], absent=[""])
        with pytest.raises(LayoutError, match=r"^Observations reads the columns \['obs_value', 'obs_status'\]"):
            fr.Reader(self.Series, series, shape=shape)

    @pytest.mark.parametrize("note", sdmx.UNANNOTATED)
    def test_a_series_without_exactly_its_annotations_is_refused(self, note: bytes) -> None:
        with pytest.raises(
            UnknownLayoutError,
            match=r"^the series 'S1' of the D data set of the body lacks its annotations \['Title'\]$",
        ):
            self._SERIES.rows(sdmx.message(sdmx.one(b"S1", b"", note=note)))

    @pytest.mark.parametrize(
        ("body", "error", "words"),
        [
            (
                sdmx.message(sdmx.GOOD).replace(b"MessageGroup", b"Other"),
                UnknownLayoutError,
                (
                    r"^the root of the body is <\{http://www\.SDMX\.org/resources/SDMXML/schemas/v1_0/message\}Other>, "
                    r"not <\{http://www\.SDMX\.org/resources/SDMXML/schemas/v1_0/message\}MessageGroup>$"
                ),
            ),
            (
                sdmx.message(sdmx.GOOD)[:-20],
                TruncatedFileError,
                r"^the body is not well-formed XML: ",  # then libxml2's own words, as its version writes them
            ),
            (
                sdmx.message(sdmx.GOOD).replace(b'id="D"', b'id="E"'),
                UnknownLayoutError,
                r"^the body holds no D data set; it holds \['E'\]$",
            ),
            (sdmx.message(), ReadError, r"^the D data set of the body holds no series$"),
            (
                sdmx.message()
                .replace(b"<x:DataSet", sdmx.GOOD + b"<x:DataSet")
                .replace(b"<message:MessageGroup ", b'<message:MessageGroup xmlns:k="urn:k" '),
                UnknownLayoutError,
                r"^a <\{urn:k\}Series> of the body sits outside any <\{urn:x\}DataSet>$",
            ),
            (
                sdmx.message(sdmx.GOOD.replace(b"k:Series", b"x:Series"), sdmx.GOOD),
                UnknownLayoutError,
                r"^in the D data set, the body holds <\{urn:x\}Series> where a series should be$",
            ),
            (
                sdmx.message().replace(b"<x:DataSet", sdmx.GOOD + b"<x:DataSet").replace(b'xmlns:k="urn:k"', b""),
                ReadError,
                r"^the body is not well-formed XML: the prefix k of <k:Series> is bound to no namespace",
            ),
            (
                sdmx.message(b"<x:note/>", sdmx.GOOD),
                UnknownLayoutError,
                r"^in the D data set, the body holds <\{urn:x\}note> where a series should be$",
            ),
            (
                sdmx.message(sdmx.GOOD, b"text", sdmx.GOOD),
                UnknownLayoutError,
                r"^in the D data set, the body holds 'text' where a series should be$",
            ),
            (
                sdmx.message(b"text", sdmx.GOOD),
                UnknownLayoutError,
                r"^in the D data set, the body holds 'text' where a series should be$",
            ),
            (
                sdmx.message(sdmx.GOOD, b"<x:note/>"),
                UnknownLayoutError,
                r"^in the D data set, the body holds other than series$",
            ),
            (
                sdmx.message(sdmx.GOOD, sdmx.GOOD),
                ReadError,
                r"^the D data set of the body lists the series 'S1' twice$",
            ),
            (
                sdmx.message(sdmx.GOOD).replace(b"</x:DataSet>", b'</x:DataSet><x:note/><x:DataSet id="E"/>'),
                UnknownLayoutError,
                r"^the body holds a data set somewhere other than after the last, in its root$",
            ),
            (
                sdmx.message(sdmx.GOOD).replace(b"</x:DataSet>", b"</x:DataSet>text"),
                UnknownLayoutError,
                r"^the body holds other than data sets after its last$",
            ),
            (
                sdmx.message(sdmx.GOOD).replace(b"</x:DataSet>", b"</x:DataSet><x:note/>"),
                UnknownLayoutError,
                r"^the body holds other than data sets after its last$",
            ),
            (
                sdmx.message()
                .replace(b'<x:DataSet id="D" xmlns:k="urn:k">', b'<x:a><x:DataSet id="D" xmlns:k="urn:k">')
                .replace(b"</x:DataSet>", b"</x:DataSet></x:a>"),
                UnknownLayoutError,
                r"^the body holds a data set somewhere other than after the last, in its root$",
            ),
            (
                sdmx.message(sdmx.GOOD.replace(b' FREQ="M"', b"")),
                UnknownLayoutError,
                (
                    r"^the series 'S1' of the D data set of the body carries \['SERIES_NAME'\], "
                    r"not \['FREQ', 'SERIES_NAME'\]$"
                ),
            ),
        ],
        ids=[
            "another root",
            "cut short",
            "another data set",
            "no series",
            "a series outside the data set",
            "a series of another namespace",
            "a series of a prefix bound to none",
            "an element before a series",
            "text between series",
            "text before a series",
            "an element after the series",
            "a series twice",
            "a data set after an element",
            "text after the data set",
            "an element after the data set",
            "a data set inside an element",
            "a series without an attribute",
        ],
    )
    def test_a_message_that_is_not_its_format_s_is_refused(
        self, body: bytes, error: type[ReadError], words: str
    ) -> None:
        with pytest.raises(error, match=words):
            self._SERIES.rows(body)

    _FRB: typing.ClassVar = "http://www.federalreserve.gov/structure/compact/common"

    class Release(msgspec.Struct, frozen=True, gc=False):
        """A Federal Reserve release's series (H.15's): its codes, and the two descriptions every series carries."""

        series_name: str
        freq: str
        unit_mult: str
        short_description: Annotated[str, fr.Annotation("Short Description")]
        long_description: Annotated[str, fr.Annotation("Long Description")]

    def _release(self, *series: bytes) -> bytes:
        """Return a release zip, its ``H15_data.xml`` a data set of *series* in the Board's names."""
        message = (
            b"<message:MessageGroup "
            + sdmx.M
            + b' xmlns:common="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/common"'
            b' xmlns:frb="'
            + self._FRB.encode()
            + b'"><frb:DataSet id="H15" xmlns:kf="urn:kf">'
            + b"".join(series)
            + b"</frb:DataSet></message:MessageGroup>"
        )
        return _zipped({"H15_data.xml": message, "H15_struct.xml": b"<message:Structure/>"})

    @staticmethod
    def _series(name: bytes, *notes: tuple[bytes, bytes]) -> bytes:
        annotations = b"".join(
            b"<common:Annotation><common:AnnotationType>" + kind + b"</common:AnnotationType>"
            b"<common:AnnotationText>" + text + b"</common:AnnotationText></common:Annotation>"
            for kind, text in notes
        )
        return (
            b'<kf:Series SERIES_NAME="'
            + name
            + b'" FREQ="129" UNIT_MULT="1e+09"><frb:Annotations>'
            + annotations
            + b'</frb:Annotations><frb:Obs OBS_STATUS="A" OBS_VALUE="4.33" TIME_PERIOD="2026-01-02"/></kf:Series>'
        )

    def test_a_federal_reserve_release_s_series_stream_from_its_zip(self) -> None:
        format = fr.Sdmx(  # noqa: A001 (the stage's name)
            data_set="H15",
            root="message:MessageGroup",
            data_set_element="frb:DataSet",
            series="kf:Series",
            observation="frb:Obs",
            annotations="frb:Annotations",
            namespaces={"frb": self._FRB, "kf": "urn:kf"},
            rows="series",
        )
        reader = fr.Reader(self.Release, format, source=fr.Zip(re.compile(r"[^/]*_data\.xml")))
        described = ((b"Short Description", b"1-year Treasury"), (b"Long Description", b"Market yield &amp; more"))
        body = self._release(self._series(b"RIFLGFCY01_N.B", *described))
        expected = [self.Release("RIFLGFCY01_N.B", "129", "1e+09", "1-year Treasury", "Market yield & more")]
        assert reader.rows(body) == expected
        # The annotations in another order than the struct's are refused.
        swapped = self._release(self._series(b"RIFLGFCY01_N.B", *reversed(described)))
        with pytest.raises(
            UnknownLayoutError,
            match=r"^the series 'RIFLGFCY01_N\.B' of the H15 data set of H15_data\.xml lacks its annotations "
            r"\['Short Description', 'Long Description'\]$",
        ):
            reader.rows(swapped)

    def test_a_series_of_no_annotations_may_have_no_annotations_element(self) -> None:
        class Bare(msgspec.Struct, frozen=True, gc=False):
            series_name: str
            freq: str

        reader = fr.Reader(Bare, dataclasses.replace(_SDMX_FORMAT, rows="series"))
        for note in (b"", b"<x:Annotations/>"):
            body = sdmx.message(sdmx.one(b"S1", sdmx.TWO, note=note))
            assert reader.rows(body) == [Bare("S1", "M")]
        with pytest.raises(UnknownLayoutError, match=r"lacks its annotations \[\]$"):
            reader.rows(sdmx.message(sdmx.one(b"S1", sdmx.TWO)))

    def test_an_empty_text_is_an_empty_cell(self) -> None:
        class Written(msgspec.Struct, frozen=True, gc=False):
            series_name: str
            freq: Annotated[str, AsWritten()]
            title: Annotated[str, fr.Annotation("Title"), AsWritten()]

        series = sdmx.one(b"S1", b"", note=sdmx.NOTE % b"").replace(b'FREQ="M"', b'FREQ=""')
        body = sdmx.message(series)
        with pytest.raises(ReadError, match=r"^the \['freq', 'title'\] columns have an empty cell, .*: row 1$"):
            self._SERIES.rows(body)
        assert fr.Reader(Written, dataclasses.replace(_SDMX_FORMAT, rows="series")).rows(body) == [
            Written("S1", "", "")
        ]

    @pytest.mark.parametrize(
        ("build", "words"),
        [
            (
                lambda: fr.Reader(TestAnSdmxDataSetsSeries.Series, _SDMX_FORMAT),
                r"^the fields \['title'\] read an SDMX series' Annotation, which only Sdmx\(rows='series'\) reads$",
            ),
            (
                lambda: fr.Reader(TestAnSdmxDataSetsSeries.Series, fr.Csv()),
                r"^the fields \['title'\] read an SDMX series' Annotation, which only Sdmx\(rows='series'\) reads$",
            ),
            (
                lambda: fr.Reader(
                    msgspec.defstruct("Keyed", [("name", Annotated[str, fr.Annotation("Name")])], frozen=True),
                    dataclasses.replace(_SDMX_FORMAT, rows="series"),
                ),
                r"^the field 'name' is the series' key, an attribute, so it takes no Annotation$",
            ),
            (
                lambda: fr.Reader(
                    msgspec.defstruct(
                        "Placed",
                        [("name", str), ("n", Annotated[int, fr.Numbered(of="file"), fr.Annotation("N")])],
                        frozen=True,
                    ),
                    dataclasses.replace(_SDMX_FORMAT, rows="series"),
                ),
                r"^the field 'n' is Numbered, so no cell holds it and it takes no Annotation$",
            ),
            (
                lambda: dataclasses.replace(_SDMX_FORMAT, rows="each"),
                r"^an Sdmx reads a row per observation or per series, not 'each'$",
            ),
        ],
        ids=["observations", "a csv", "the key", "numbered", "rows"],
    )
    def test_what_no_series_read_reads_is_refused_when_built(
        self, build: typing.Callable[[], object], words: str
    ) -> None:
        with pytest.raises(LayoutError, match=words):
            build()


class TestASheetCellReadByACleanerOfOnesOwn:
    """A sheet's cells rewritten by a ``Cleaner`` of one's own (``cells=``) before they are read.

    A cleaner sees each column's text and its ``Column``; a number field whose cells may be text is ``NumberText()``.
    """

    #: A close and its change in one text cell, ``13.25 (+0.75)`` (Cboe's VXO archive has one): the first is the close.
    _CLOSE: typing.ClassVar = r"^(\d+\.\d+) \([+-]\d+\.\d+\)$"

    class Day(msgspec.Struct, frozen=True, gc=False):
        day: Annotated[dt.date, Label("Date")]
        close: Annotated[float, Label("Close"), NumberText()]

    @pytest.mark.parametrize(
        ("rows", "expected"),
        [
            (
                [[dt.date(2026, 1, 2), 13.5], [dt.date(2026, 1, 5), "13.25 (+0.75)"], [dt.date(2026, 1, 6), "13.5"]],
                [Day(dt.date(2026, 1, 2), 13.5), Day(dt.date(2026, 1, 5), 13.25), Day(dt.date(2026, 1, 6), 13.5)],
            ),
            (
                [[dt.date(2026, 1, 2), "13.25 0.75"]],
                pytest.raises(ReadError, match=r"^the 'Close' cell '13\.25 0\.75' is not a number: row 2$"),
            ),
            (
                [[dt.date(2026, 1, 2), "13.25 (+x)"]],
                pytest.raises(ReadError, match=r"^the 'Close' cell '13\.25 \(\+x\)' is not a number: row 2$"),
            ),
        ],
        ids=["read", "two numbers", "no change"],
    )
    def test_a_close_written_with_its_change_is_its_first_number(
        self, rows: list[list[Cell]], expected: object
    ) -> None:
        close = self._CLOSE

        class First:
            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                return cells.str.replace(close, "${1}") if column.field == "close" else cells

        body = workbook({"S": [["Date", "Close"], *rows]})
        _reads_as(fr.Reader(self.Day, fr.Sheet(), cells=First()).rows, body, expected)

    #: A month's total a file publishes in error (SF Fed's PCE distribution writes its first a lone backtick).
    _ERRATUM: typing.ClassVar = "`"

    class Month(msgspec.Struct, frozen=True, gc=False):
        month: Annotated[str, Label("Month")]
        total: Annotated[float | None, Label("Total")]

    @pytest.mark.parametrize(
        ("first", "expected"),
        [
            ("`", [Month("1960-01", None), Month("1960-02", 1.5)]),
            (
                2.5,
                pytest.raises(
                    ReadError, match=r"^the first month's total is no longer the erratum '`': re-read the file$"
                ),
            ),
            (
                None,
                pytest.raises(
                    ReadError, match=r"^the first month's total is no longer the erratum '`': re-read the file$"
                ),
            ),
            (
                "x",
                pytest.raises(
                    ReadError, match=r"^the first month's total is no longer the erratum '`': re-read the file$"
                ),
            ),
        ],
        ids=["the erratum", "a number", "empty", "other text"],
    )
    def test_a_known_erratum_in_a_first_cell_is_no_value_and_raises_once_it_is_gone(
        self, first: Cell, expected: object
    ) -> None:
        erratum = self._ERRATUM

        def blanked(text: pl.Series) -> pl.Series:
            """Return *text* without its erratum, its first cell; raise where that is no longer the erratum."""
            if text.is_empty() or text[0] != erratum:
                msg = f"the first month's total is no longer the erratum {erratum!r}: re-read the file"
                raise ReadError(msg)
            return text.scatter(0, None)

        class Erratum:
            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                return blanked(cells) if column.field == "total" else cells

        body = workbook({"S": [["Month", "Total"], ["1960-01", first], ["1960-02", 1.5]]})
        _reads_as(fr.Reader(self.Month, fr.Sheet(), cells=Erratum()).rows, body, expected)

    #: A date written in a text column's cell as a date cell's text is written, read as the date alone.
    _STAMP: typing.ClassVar = r"^(\d{4}-\d{2}-\d{2}) 00:00:00$"

    class Source(msgspec.Struct, frozen=True, gc=False):
        code: Annotated[str, Label("Code")]
        since: Annotated[str, Label("Since")]

    def test_a_text_column_s_stamps_are_their_dates(self) -> None:
        stamp = self._STAMP

        class Dates:
            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                return cells.str.replace(stamp, "${1}") if column.scalar is str else cells

        body = workbook({"S": [["Code", "Since"], ["A", "2026-01-02 00:00:00"], ["B", "Not yet"]]})
        rows = fr.Reader(self.Source, fr.Sheet(), cells=Dates()).rows(body)
        assert rows == [self.Source("A", "2026-01-02"), self.Source("B", "Not yet")]

    def test_a_text_column_s_date_cell_is_rewritten_by_a_reader_derived_from_one_that_reads_it_as_written(self) -> None:
        """A date cell (EIA's) is a text field's only ``AsWritten()``, as its text, which no cleaner rewrites: a
        ``Derived`` reader rewrites the frame of a reader that reads it so.
        """
        stamp = self._STAMP

        class Written(msgspec.Struct, frozen=True, gc=False):
            code: Annotated[str, Label("Code")]
            since: Annotated[str, Label("Since"), AsWritten()]

        body = workbook({"S": [["Code", "Since"], ["A", dt.date(2026, 1, 2)], ["B", "Not yet"]]})
        with pytest.raises(ReadError, match=r"^the 'Since' cell .* is not a text cell: mark the field AsWritten\(\)"):
            fr.Reader(self.Source, fr.Sheet()).rows(body)
        written = fr.Reader(Written, fr.Sheet())
        assert written.frame(body)["since"].to_list() == ["2026-01-02 00:00:00", "Not yet"]

        def dated(frame: pl.DataFrame, read: fx.ReadContext) -> pl.DataFrame:
            del read
            return frame.select(pl.col("code").alias("Code"), pl.col("since").str.replace(stamp, "${1}").alias("Since"))

        reader = fr.Reader(self.Source, fr.Derived(inner=written, transform=dated))
        assert reader.rows(body) == [self.Source("A", "2026-01-02"), self.Source("B", "Not yet")]

    #: A figure written as text with thousands and a star (CFTC's FCM sheets: ``-1,249,056*``).
    _STARRED: typing.ClassVar = r"^-?(\d+|\d{1,3}(,\d{3})+)(\.\d+)?\*$"

    class Firm(msgspec.Struct, frozen=True, gc=False):
        as_of: Annotated[dt.date, Label("As of"), Format("%m/%d/%Y")]
        figure: Annotated[float | None, Label("Figure"), NumberText()]

    @pytest.mark.parametrize(
        ("rows", "expected"),
        [
            (
                [[_DAY, 1234.5], [" 01/13/2026 ", "1,234*"], ["01/14/2026", "-1,249,056*"], [_DAY, None]],
                [
                    Firm(_DAY, 1234.5),
                    Firm(dt.date(2026, 1, 13), 1234.0),
                    Firm(dt.date(2026, 1, 14), -1249056.0),
                    Firm(_DAY, None),
                ],
            ),
            (
                [[" 01/13/2026 ", "1,234"]],
                pytest.raises(ReadError, match=r"^the 'Figure' cell '1,234' is not a number: row 2$"),
            ),
            (
                [["13/01/2026", 1.0]],
                pytest.raises(
                    ReadError, match=r"^the 'As of' cell '13/01/2026' is not a date written %m/%d/%Y: row 2$"
                ),
            ),
            ([[_DAY, "12*3"]], pytest.raises(ReadError, match=r"^the 'Figure' cell '12\*3' is not a number: row 2$")),
        ],
        ids=["read", "unstarred", "no date", "no figure"],
    )
    def test_dates_written_as_text_beside_starred_figures(self, rows: list[list[Cell]], expected: object) -> None:
        starred = self._STARRED

        class Figures:
            def clean(self, cells: pl.Series, column: Column) -> pl.Series:
                if column.scalar is dt.date:
                    return cells.str.strip_chars(" ")
                if column.scalar is not float:
                    return cells
                figures = cells.str.replace_all("[,*]", "")
                return pl.select(pl.when(cells.str.contains(starred)).then(figures).otherwise(cells)).to_series()

        body = workbook({"S": [["As of", "Figure"], *rows]})
        _reads_as(fr.Reader(self.Firm, fr.Sheet(), cells=Figures()).rows, body, expected)
