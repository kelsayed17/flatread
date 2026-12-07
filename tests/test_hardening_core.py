"""Hardening held through the readers: zips, text, cells, SDMX, XML, and the error kinds told apart.

A hostile or damaged zip, a body cut or not UTF-8, a cell typed strictly, a field declared wrong, an SDMX message or an
XML document refused: each read raises the error its fault calls for, naming the row by its line in the file.
"""

import contextlib
import dataclasses
import datetime as dt
import io
import math
import pickle
import re
import struct
import sys
import typing
import zipfile
import zlib
from typing import Annotated, Literal

import msgspec
import polars as pl
import pytest

import flatread as fr
from flatread import _native
from flatread import extend as fx
from flatread._zip import _zip64_sizes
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
from flatread.fields import AsWritten, Flag, Format, Label, NonFinite
from tests.support import sdmx
from tests.support.xlsx import workbook
from tests.support.zips import HOSTILE, chunked

if typing.TYPE_CHECKING:
    from collections.abc import Callable

# --- The error kinds --------------------------------------------------------------------------------------------------


def test_both_kinds_are_value_errors_and_neither_is_the_other() -> None:
    assert issubclass(ReadError, ValueError)
    assert issubclass(LayoutError, ValueError)
    assert not issubclass(LayoutError, ReadError)
    assert not issubclass(ReadError, LayoutError)


_KINDS = (TruncatedFileError, ControlTotalError, UnknownLayoutError, CorruptArchiveError, EncodingError)


@pytest.mark.parametrize("kind", _KINDS, ids=lambda kind: kind.__name__)
def test_each_kind_is_a_read_error_built_from_its_message_alone(kind: type[ReadError]) -> None:
    assert issubclass(kind, ReadError)
    assert not issubclass(kind, LayoutError)
    error = kind("the body is not its file")
    assert type(error)(str(error)).args == ("the body is not its file",)


# --- Zips -------------------------------------------------------------------------------------------------------------


class _Row(msgspec.Struct, frozen=True, gc=False):
    a: Annotated[int, Label("a")]


_CSV = b"a\n" + b"1\n" * 200
_X_CSV = re.compile(r"x\.csv")


def _zip(*members: tuple[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in members:
            archive.writestr(name, data, compress_type=method)
    return out.getvalue()


def _patched(body: bytes, local: int, central: int, value: Callable[[int], int]) -> bytes:
    """Return *body* with the 2-byte field at *local* in its local header and *central* in its central one changed."""
    patched = bytearray(body)
    for signature, at in ((b"PK\x03\x04", local), (b"PK\x01\x02", central)):
        where = patched.find(signature) + at
        struct.pack_into("<H", patched, where, value(struct.unpack_from("<H", patched, where)[0]))
    return bytes(patched)


def _listed_twice(body: bytes) -> bytes:
    """Return the one-member zip *body* with its central directory listing its member twice."""
    start, end = body.find(b"PK\x01\x02"), body.find(b"PK\x05\x06")
    entry = body[start:end]
    tail = bytearray(body[end:])
    struct.pack_into("<HHII", tail, 8, 2, 2, 2 * len(entry), start)
    return body[:start] + entry * 2 + bytes(tail)


class _Obs(msgspec.Struct, frozen=True, gc=False):
    series_name: str
    time_period: Annotated[dt.date, Format("%Y-%m")]
    obs_value: float | None
    obs_status: str


_SDMX = fr.Sdmx(
    data_set="D",
    root="message:MessageGroup",
    data_set_element="x:DataSet",
    series="k:Series",
    observation="x:Obs",
    annotations="x:Annotations",
    namespaces={"x": "urn:x", "k": "urn:k"},
)


def _observations(source: fx.Source | None = None) -> fr.Reader[_Obs]:
    """Return a reader of the D data set's observations: the bare body's, or the message *source* opens."""
    shape = fr.Observations(statuses=("A", "M"), absent=("",))
    return fr.Reader(_Obs, _SDMX, shape=shape, source=source)


#: Each reader that reads a zip's ``x.csv``: as a member, a file published zipped or not, a part, an SDMX message.
_ZIP_READERS: dict[str, fr.Reader[typing.Any]] = {
    "a member": fr.Reader(_Row, fr.Csv(), source=fr.Zip(_X_CSV)),
    "zipped or bare": fr.Reader(_Row, fr.Csv(), source=fr.Zip(_X_CSV, bare=True)),
    "every member": fr.Reader(_Row, fr.Csv(), source=fr.Zip(_X_CSV, every=True)),
    "an SDMX message": _observations(fr.Zip(_X_CSV)),  # its stream read as lxml parses it
}


@pytest.mark.parametrize("reader", _ZIP_READERS)
@pytest.mark.parametrize("body", HOSTILE.values(), ids=HOSTILE)
def test_a_zip_zipfile_fails_on_raises_a_corrupt_archive(reader: str, body: bytes) -> None:
    with pytest.raises(CorruptArchiveError, match=r"^the (zip's 'x\.csv' will not inflate|body is (a )?(not )?a zip)"):
        _ZIP_READERS[reader].frame(body)


@pytest.mark.parametrize("reader", _ZIP_READERS)
def test_a_zip_listing_a_name_twice_raises(reader: str) -> None:
    """A name listed twice is refused: zipfile would read its one member once per listing, a zip bomb of entries."""
    with pytest.raises(CorruptArchiveError, match=r"^the zip lists 'x\.csv' more than once$"):
        _ZIP_READERS[reader].frame(_listed_twice(_zip(("x.csv", _CSV))))


#: A reader of ``x.csv`` in ``inner.zip``, a zip the body's zip holds.
_IN_A_ZIP = fr.Reader(_Row, fr.Csv(), source=fr.Zip(_X_CSV, source=fr.Zip("inner.zip")))


@pytest.mark.parametrize("body", [*HOSTILE.values(), _listed_twice(_zip(("x.csv", _CSV)))], ids=[*HOSTILE, "twice"])
def test_a_zip_in_a_zip_that_a_safe_read_refuses_is_named_by_its_path(body: bytes) -> None:
    words = r"^the zip's 'inner\.zip(/x\.csv' will not inflate|' is not a zip|' lists 'x\.csv' more than once)"
    with pytest.raises(CorruptArchiveError, match=words) as caught:
        _IN_A_ZIP.frame(_zip(("inner.zip", body)))
    assert caught.value.member in {"inner.zip", "inner.zip/x.csv"}  # the zip it is in, or the member once it opened


def test_a_zip_member_whose_crc_fails_is_a_corrupt_archive() -> None:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("x.csv", "a\n1\n")
    with pytest.raises(CorruptArchiveError, match="Bad CRC-32"):
        _ZIP_READERS["a member"].rows(held.getvalue().replace(b"a\n1", b"a\n2"))


def test_a_workbook_s_part_past_the_inflate_cap_or_that_will_not_inflate_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ``.xlsx`` is a zip: its workbook part, read to find its sheets, is inflated within the cap, CRC checked."""
    stored = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(workbook({"S": [["a"], [1]]}))) as parts, zipfile.ZipFile(stored, "w") as archive:
        for name in parts.namelist():
            archive.writestr(name, parts.read(name), compress_type=zipfile.ZIP_STORED)
    body = stored.getvalue()
    reader = fr.Reader(_Row, fr.Sheet(sheet="S"))
    assert reader.rows(body) == [_Row(1)]
    with pytest.raises(CorruptArchiveError, match=r"^the zip's 'xl/workbook\.xml' will not inflate: Bad CRC-32"):
        reader.rows(body.replace(b"<sheets>", b"<sheetz>", 1))
    monkeypatch.setattr("flatread._zip._INFLATED_MAX", 10)
    with pytest.raises(ReadError, match=r"^the zip's 'xl/workbook\.xml' inflates to \d+ bytes, over 10$"):
        reader.rows(body)


def test_a_zip_s_member_is_read_by_its_exact_name_and_a_body_that_is_no_zip_refused() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("t.xlsx", b"x")
        archive.writestr("t.csv", b"a\n1\n")
    reader = fr.Reader(_Row, fr.Csv(), source=fr.Zip(re.compile(re.escape("t.csv"))))
    assert reader.rows(out.getvalue()) == [_Row(1)]
    with pytest.raises(CorruptArchiveError, match=r"^the body is not a zip"):
        reader.rows(b"not a zip")


class _Kinded:
    """A format of one's own whose cells are of kinds but stores no date: a keyed report refuses it as it reads."""

    def grid(self, stream: fx.Stream, read: fx.ReadContext) -> fx.Cells:
        del stream, read
        text = pl.DataFrame({"0": ["name", "a"], "1": ["year", "2026"], "2": ["count", "1"]})
        kinds = pl.DataFrame({name: ["text"] * text.height for name in text.columns})  # a kind for each cell
        return fx.Cells(text=text, raw=pl.Series("raw", ["", ""]), numbers=pl.Series("number", [1, 2]), kinds=kinds)


def test_a_reader_declared_wrong_raises_as_one_from_a_zip_s_member_and_its_parts() -> None:
    """A LayoutError raised reading a part passes the handlers that name a member: it is no fault of the body."""
    body = _zip(("x.txt", b"name,year,count\na,2026,1\n"))
    for source in (fr.Zip(re.compile(r"x\.txt")), fr.Zip(re.compile(r"x\.txt"), every=True)):
        reader = fr.Reader(_KeyedCount, _Kinded(), shape=fr.Keyed(key="year"), source=source)
        with pytest.raises(LayoutError, match=r"^a keyed report reads text lines, not a sheet's cells$"):
            reader.rows(body)
    with pytest.raises(LayoutError, match=r"^a keyed report reads text lines, not a sheet's cells$"):
        fr.Reader(_KeyedCount, fr.Sheet(), shape=fr.Keyed(key="year"))  # a sheet's, refused when it is built


def test_a_zip64_record_is_found_among_a_headers_extra_records() -> None:
    timestamp = struct.pack("<HH", 0x5455, 5) + b"\x01" + bytes(4)
    both = struct.pack("<HHQQ", 1, 16, 5 << 32, 4 << 32)  # the text's size, then the data's
    assert _zip64_sizes(timestamp + both, 0xFFFFFFFF, 0xFFFFFFFF) == (4 << 32, 5 << 32)
    assert _zip64_sizes(struct.pack("<HHQ", 1, 8, 5 << 32), 7, 0xFFFFFFFF) == (7, 5 << 32)  # one, the header's to give
    assert _zip64_sizes(struct.pack("<HHQ", 1, 8, 4 << 32), 0xFFFFFFFF, 9) == (4 << 32, 9)
    assert _zip64_sizes(struct.pack("<HH", 1, 0), 7, 9) == (7, 9)
    offset = struct.pack("<HHQQQ", 1, 24, 5 << 32, 4 << 32, 3 << 32)  # a central header's offset too: past the two
    assert _zip64_sizes(offset, 0xFFFFFFFF, 0xFFFFFFFF) == (4 << 32, 5 << 32)
    disk = struct.pack("<HHQQQI", 1, 28, 5 << 32, 4 << 32, 3 << 32, 0)  # and its disk's number
    assert _zip64_sizes(disk, 0xFFFFFFFF, 0xFFFFFFFF) == (4 << 32, 5 << 32)
    assert _zip64_sizes(timestamp, 7, 9) == (7, 9)
    assert _zip64_sizes(b"", 7, 9) == (7, 9)


def _local(name: str, data: bytes) -> bytes:
    """Return a zip of one stored member: its local header and data, then its directory's signature.

    That is all a forward read needs: the signature shows the member's sizes were its own.
    """
    encoded = name.encode()
    header = struct.pack(
        "<IHHHHHIIIHH", 0x04034B50, 20, 0, 0, 0, 0, zlib.crc32(data), len(data), len(data), len(encoded), 0
    )
    return header + encoded + data + b"PK\x01\x02"


async def test_a_zip_stored_however_deep_in_the_zip_raises_without_recursing() -> None:
    async def streamed(body: bytes) -> bytes:
        return b"".join([text async for text in fr.stream_zip(chunked(body, 7), member=_X_CSV, nested=True)])

    assert await streamed(_local("a.zip", _local("x.csv", b"a\n"))) == b"a\n"
    deep = _local("x.csv", b"a\n")
    for _ in range(1000):
        deep = _local("a.zip", deep)
    with pytest.raises(ReadError, match=r"^the zip's 'a\.zip' is a zip in the zip stored in the zip, which is not"):
        await streamed(deep)


# --- Text -------------------------------------------------------------------------------------------------------------


class _Pair(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    value: Annotated[float, Label("Value")]


_PAIRS = fr.Reader(_Pair, fr.Csv())


@pytest.mark.parametrize(
    ("body", "message"),
    [(b"", "the body is empty"), (b"  \n", "the body is empty"), (b"Name,Value\n", "the body is a header and no rows")],
    ids=["no bytes", "whitespace", "a header alone"],
)
def test_a_body_with_nothing_to_read_is_empty(body: bytes, message: str) -> None:
    with pytest.raises(EmptyBodyError, match=f"^{message}$"):
        _PAIRS.rows(body)


def test_a_short_row_is_ragged_naming_its_line() -> None:
    # a row is numbered by its line in the file
    with pytest.raises(RaggedRowError, match=r"^row 3 has 1 field, not the header's 2$") as raised:
        _PAIRS.rows(b"Name,Value\na,1\nb\n")
    assert raised.value.row == 3


def test_a_header_that_is_not_the_labels_is_named() -> None:
    with pytest.raises(UnknownLayoutError, match=r"^the header \['NAME', 'VALUE'\] is not \['Name', 'Value'\]$"):
        _PAIRS.rows(b"NAME,VALUE\na,1\n")
    with pytest.raises(UnknownLayoutError, match=r"^the header \['Name'\] is not \['Name', 'Value'\]$"):
        _PAIRS.rows(b"Name\na\n")


@pytest.mark.parametrize("body", [b"Name,Value\n\xff,1\n", b"Na\xffme,Value\na,1\n"], ids=["a cell", "the header"])
def test_bytes_that_are_not_utf8_are_an_encoding_error(body: bytes) -> None:
    with pytest.raises(EncodingError, match=r"^the body is not UTF-8: "):
        _PAIRS.rows(body)


class _Stamped(msgspec.Struct, frozen=True, gc=False):
    stamp: str
    a: Annotated[str, Label("A")]


def test_a_title_or_a_trailer_that_is_not_utf8_is_an_encoding_error() -> None:
    # the whole body is split first, so a trailer or a title that is not UTF-8 refuses it
    trailer = fr.Reader(_Stamped, fr.Csv(), table=fr.Trailer(re.compile(r"at (?P<stamp>.+)")))
    title = fr.Reader(_Stamped, fr.Csv(), table=fr.Titled([re.compile(r"at (?P<stamp>.+)")]))
    for read, body in ((trailer.rows, b"A\nx\nat caf\xe9\n"), (title.rows, b"at caf\xe9\nA\nx\n")):
        with pytest.raises(EncodingError, match=r"^the body is not UTF-8: "):
            read(body)


def test_a_crlf_body_ending_in_a_cr_alone_was_cut() -> None:
    """A cut between a CRLF's CR and LF left a line ending that looks whole, and the rows after it unread."""
    with pytest.raises(TruncatedFileError, match=r"between the CR and the LF: it was cut$"):
        fr.Reader(_Pair, fr.Csv(final_line_ending=True)).rows(b"Name,Value\r\na,1\r\nb,2\r")


@pytest.mark.parametrize(("body", "row"), [(b'a\n"', 2), (b'a\n1\n"', 3)])
def test_a_quote_left_open_at_the_end_was_cut(body: bytes, row: int) -> None:
    """Bodies polars' CSV reader panicked on: split as ``csv`` splits them, a cell open to their end."""
    with pytest.raises(TruncatedFileError, match=rf"^row {row}: unexpected end of data$"):
        fr.Reader(_Row, fr.Csv()).rows(body)


class _Letter(msgspec.Struct, frozen=True, gc=False):
    letter: Annotated[str, fr.Span(0, 1)]


_PAST_4_GIB = r"^the body is 4294967296 bytes, past the 4294967295 \(4 GiB\) a body is split to$"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows commits the 4 GiB that bytes(2**32) asks for")
def test_a_body_past_4_gib_is_refused_unread() -> None:
    """A split's views reach their text at a 32-bit offset: a longer body is refused before it is read, not panicked on.

    ``bytes(2**32)`` is zeros the OS lends a page at a time as they are touched, and the refusals touch none.
    """
    body = bytes(2**32)
    with pytest.raises(_native.SplitError) as raised:
        _native.split_csv(body, ",", '"', True)  # noqa: FBT003 (the native signature)
    assert raised.value.args[1:] == (None, "long")
    with pytest.raises(ReadError, match=_PAST_4_GIB):
        _PAIRS.rows(body)
    with pytest.raises(ReadError, match=_PAST_4_GIB):  # holding a NUL, its lines are split natively
        fr.Reader(_Letter, fr.Fixed(), table=fr.Headerless()).rows(body)


def test_the_refusal_of_a_body_past_4_gib_is_a_read_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both callers of the native splitter raise its refusal as ``ReadError``: on Windows too, the refusal stood in."""
    message = "the body is 4294967296 bytes, past the 4294967295 (4 GiB) a body is split to"

    def refused(*args: object) -> typing.NoReturn:
        del args
        raise _native.SplitError(message, None, "long")

    monkeypatch.setattr(_native, "split_csv", refused)
    with pytest.raises(ReadError, match=_PAST_4_GIB) as raised:
        _PAIRS.rows(b"Name,Value\na,1\n")
    assert type(raised.value) is ReadError
    with pytest.raises(ReadError, match=_PAST_4_GIB) as raised:
        fr.Reader(_Letter, fr.Fixed(), table=fr.Headerless()).rows(b"a\x00\n")
    assert type(raised.value) is ReadError


class _A(msgspec.Struct, frozen=True, gc=False):
    a: Annotated[str | None, Label("a")]


def test_a_ragged_csv_is_padded_to_its_bound_and_refused_past_it() -> None:
    """A header, a row of 1023 commas and short rows: its 2^20 cells split, and a row more is refused before it pads.

    Its rows padded to the widest, each column counted as 512 cells more, a CSV holds at most 4 cells a byte of it
    (2^20 under 256 KiB). A row of 10,000 commas over 10,000 short rows, 29 KiB, held 1.7 GB before the finder refused
    the wide row.
    """
    at = b"a\n" + b"," * 1023 + b"\n" + b"x\n" * 510
    with pytest.raises(RaggedRowError, match=r"^row 2 has 1024 fields, not the header's 1$"):
        fr.Reader(_A, fr.Csv()).rows(at)
    for table in (fr.Header(), fr.Cut()):
        with pytest.raises(
            ReadError, match=r"^row 2 widens the grid past the 1048576 cells a body of 2048 bytes is split into$"
        ) as raised:
            fr.Reader(_A, fr.Csv(), table=table).rows(at + b"x\n")
        assert type(raised.value) is ReadError
        assert raised.value.row == 2


def test_a_cut_holds_a_text_grid_to_what_it_spends_on_a_column() -> None:
    """A cut spends some 22 KB on a column, three times what a header's read does: it counts 1,408 cells a column.

    A grid of 743 columns over 3 rows reads; one of 744, which the splitter takes (``Header`` refuses its ragged row),
    is past 2^20 cells for a cut and refused, naming its widest row.
    """
    assert fr.Reader(_A, fr.Csv(), table=fr.Cut()).rows(b"a\n" + b"," * 742 + b"\nx\n") == [_A("x")]
    wider = b"a\n" + b"," * 743 + b"\nx\n"
    with pytest.raises(RaggedRowError, match=r"^row 2 has 744 fields, not the header's 1$"):
        fr.Reader(_A, fr.Csv()).rows(wider)
    with pytest.raises(
        ReadError, match=r"^row 2 widens the grid past the 1048576 cells a cut reads of a body of 748 bytes$"
    ) as raised:
        fr.Reader(_A, fr.Csv(), table=fr.Cut()).rows(wider)
    assert type(raised.value) is ReadError
    assert raised.value.row == 2


def _noted(width: int) -> bytes:
    return b"a\n" + b"," * (width - 1) + b"\nx\nSource: none\n"


def test_a_noted_table_holds_a_text_grid_to_what_it_spends_on_a_column() -> None:
    """A noted table passes over every column for its end and its notes, some 20 KB a column: 1,280 cells a column.

    A grid of 816 columns over 4 rows is read (a header and no rows, here); one of 817 is refused, naming its widest
    row.
    """
    with pytest.raises(EmptyBodyError, match=r"^the body is a header and no rows$"):
        fr.Reader(_A, fr.Csv(), table=fr.Noted()).rows(_noted(816))
    message = r"^row 2 widens the grid past the 1048576 cells a noted table reads of a body of 834 bytes$"
    with pytest.raises(ReadError, match=message) as raised:
        fr.Reader(_A, fr.Csv(), table=fr.Noted()).rows(_noted(817))
    assert raised.value.row == 2


@pytest.mark.parametrize(
    ("body", "cells"),
    [
        (b"," * 24_999 + b"\n", 1 << 20),  # 24 KiB: read to its frame at a peak of 127 MiB, 580 MiB under Cut
        (b"," * 99_999 + b"\n", 1 << 20),  # 98 KiB: 331 MiB, 2 GB under Cut
        (b"," * 379_999 + b"\n" + b"x" * 619_999 + b"\n", 4_000_000),  # 1 MB: 957 MiB
    ],
    ids=["25,000", "100,000", "380,000"],
)
def test_a_csv_of_a_row_of_commas_is_refused_before_its_columns_are_built(body: bytes, cells: int) -> None:
    """A row of commas, a column a byte, each column some 8 KB of a read: refused before its columns are built.

    Each column counts as 512 cells, so the row widens the grid past the body's bound as its 2,045th column opens
    (its 7,798th in the 1 MB body), the frame unbuilt.
    """
    message = rf"^row 1 widens the grid past the {cells} cells a body of {len(body)} bytes is split into$"
    for table in (fr.Header(), fr.Cut()):
        with pytest.raises(ReadError, match=message):
            fr.Reader(_A, fr.Csv(), table=table).rows(body)


class _Panicking:
    """A format whose grid panics in polars' Rust code: polars' CSV reader on an unclosed quote, read directly."""

    def grid(self, stream: fx.Stream, read: fx.ReadContext) -> fx.Grid:
        del read
        pl.read_csv(stream.read(), schema={"a": pl.Int64})
        raise AssertionError  # polars panics first


def test_a_rust_panic_in_a_stage_is_a_read_error_caused_by_the_panic() -> None:
    with pytest.raises(ReadError, match=r"^the body made the reader's Rust code panic") as raised:
        fr.Reader(_Row, _Panicking()).frame(b'a\n"')
    assert type(raised.value.__cause__).__name__ == "PanicException"


class _Counted(msgspec.Struct, frozen=True, gc=False):
    count: Annotated[int, Label("Count")]
    value: Annotated[float, Label("Value")]


def test_a_mistyped_csv_cell_is_named_by_the_line_its_row_opens_on() -> None:
    # each row is numbered by the line it opens on
    with pytest.raises(ReadError, match=r"^the 'Value' cell '1\.5\.' is not a number: row 5$"):
        _PAIRS.rows(b'Name,Value\na,1\n"b\nc",2\nd,1.5.\n')
    with pytest.raises(ReadError, match=r"^the 'Count' cell '1\.5' is not a whole number: row 3$"):
        fr.Reader(_Counted, fr.Csv()).rows(b"Count,Value\n1,1\n1.5,2\n")


class _Volume(msgspec.Struct, frozen=True, gc=False):
    symbol: Annotated[str, Label("Symbol")]
    volume: Annotated[int, Label("Volume")]


class _Named(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    count: Annotated[int, Label("Count")]


def test_a_table_opens_only_where_a_row_fullmatches_its_pattern_by_the_pattern_s_own_flags() -> None:
    body = b"Symbol|Volume\nA Symbol|1\nSymbol|Volume\nB|2\n"
    sections = [fr.Sectioned(re.compile(r"Symbol\|Volume"), at=at, count=2) for at in (0, 1)]
    first, second = (fr.Reader(_Volume, fr.Csv(separator="|"), table=table) for table in sections)
    assert first.rows(body) == [_Volume("A Symbol", 1)]
    assert second.rows(body) == [_Volume("B", 2)]
    with pytest.raises(UnknownLayoutError, match=r"^the body has 1 table, at rows \[1\], not 2 from its first row$"):
        first.rows(b"Symbol|Volume\nA Symbol|1\n")
    opening = fr.Reader(_Volume, fr.Csv(separator="|"), table=fr.Sectioned(re.compile("Symbol"), count=2))
    with pytest.raises(UnknownLayoutError, match=r"^the body has 0 tables, at rows \[\], not 2 from its first row$"):
        opening.rows(body)  # a row its pattern matches the start of opens none
    for pattern in (re.compile(r"(?i)name,count"), re.compile(r"NAME,COUNT", re.IGNORECASE)):
        reader = fr.Reader(_Named, fr.Csv(), table=fr.Sectioned(pattern, at=1, count=2))
        assert reader.rows(b"Name,Count\na,1\nName,Count\nb,2\n") == [_Named("b", 2)]


class _Found(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    value: Annotated[int | None, Label("Value")]
    note: Annotated[str | None, Label("Note")]


def test_a_found_table_s_row_narrower_than_its_header_is_ragged() -> None:
    reader = fr.Reader(_Found, fr.Csv(), table=fr.Found(key="name"))
    for body, cells in (
        (b"Name,Value,Note\nA,1,x\nB,2", "2 cells.*'B', '2'"),
        (b"Name,Value,Note\nA,1,x\nB\n", "1 cell,"),
    ):
        with pytest.raises(RaggedRowError, match=rf"^row 3 has {cells}"):
            reader.rows(body)
    assert reader.rows(b"Name,Value,Note\n\n---\nA,1,x\n") == [_Found("A", 1, "x")]


class _Long(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Label("date"), Format("%Y-%m-%d")]
    written: str
    contract: str
    volume: int | None


def test_a_trailer_or_a_title_states_a_field_of_a_long_table() -> None:
    long = fr.Long(keys=re.compile(r"VX[0-9]"))
    trailed = fr.Reader(_Long, fr.Csv(), table=fr.Trailer(re.compile(r"written (?P<written>\S+)")), shape=long)
    titled = fr.Reader(_Long, fr.Csv(), table=fr.Titled([re.compile(r"written (?P<written>\S+)")]), shape=long)
    expected = [_Long(dt.date(2024, 10, 14), "now", "VX1", 1644), _Long(dt.date(2024, 10, 14), "now", "VX2", 1976)]
    assert trailed.rows(b"date,VX1,VX2\n2024-10-14,1644,1976\nwritten now\n") == expected
    assert titled.rows(b"written now\ndate,VX1,VX2\n2024-10-14,1644,1976\n") == expected


class _Day(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Format("%Y%m%d")]
    symbol: Annotated[str, Label("Symbol")]
    volume: Annotated[int | None, Label("Volume")]


def test_a_field_a_part_s_name_states_is_in_no_header() -> None:
    days = re.compile(r"f(?P<day>\d{8})\.csv")
    body = _zip(("f20240101.csv", b"Symbol,Volume\nA,1\n"), ("f20240102.csv", b"Symbol\nB\n"))
    expected = [_Day(dt.date(2024, 1, 1), "A", 1), _Day(dt.date(2024, 1, 2), "B", None)]
    for rule in (fr.Headers(lacking=((), ("volume",))), fr.Named()):
        reader = fr.Reader(_Day, fr.Csv(), table=fr.Header(header=rule), source=fr.Zip(days, every=True))
        assert reader.rows(body) == expected
    named = fr.Reader(_Day, fr.Csv(), table=fr.Header(header=fr.Named()), source=fr.Zip(days, every=True))
    with pytest.raises(UnknownLayoutError, match=r"names \['day'\], which are no field's labels$"):
        named.rows(_zip(("f20240101.csv", b"day,Symbol,Volume\n1,A,1\n")))


# --- Cells ------------------------------------------------------------------------------------------------------------


class _Numbers(msgspec.Struct, frozen=True, gc=False):
    n: Annotated[int | None, Label("n")]
    f: Annotated[float | None, Label("f")]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"n,f\n 5,1\n", r"the 'n' cell ' 5' is not a whole number: row 2"),
        (b"n,f\n1,2\n\t5,1\n", r"the 'n' cell '\\t5' is not a whole number: row 3"),
        (b'n,f\n" 5",1\n', r"the 'n' cell ' 5' is not a whole number: row 2"),
        (b"n,f\n5, 1.5\n", r"the 'f' cell ' 1\.5' is not a number: row 2"),
        (b"n,f\n5,1.5 \n", r"the 'f' cell '1\.5 ' is not a number: row 2"),
        (b"n,f\n1,0\n5,1e-400\n", r"the 'f' cell '1e-400' is not a number a float holds: it underflows to 0\.0: row 3"),
        (b"n,f\n5,-0.000e-999\n5,-2E-500\n", r"the 'f' cell '-2E-500' is not a number a float holds: it underflows"),
    ],
    ids=["leading space", "leading tab", "quoted", "float", "trailing space", "underflow", "underflow among zeros"],
)
def test_a_padded_or_underflowing_number_raises_naming_its_label_and_line(body: bytes, message: str) -> None:
    with pytest.raises(ReadError, match=f"^{message}"):
        fr.Reader(_Numbers, fr.Csv()).rows(body)


def test_every_number_polars_parses_still_reads_and_a_blank_cell_is_no_value() -> None:
    body = b'n,f\n+5,.5\n-0,1.\n05,1E+05\n,0e5\n"",-0\n  ,  \n7,1e-5\n'
    assert fr.Reader(_Numbers, fr.Csv()).rows(body) == [
        _Numbers(5, 0.5),
        _Numbers(0, 1.0),
        _Numbers(5, 100000.0),
        _Numbers(None, 0.0),
        _Numbers(None, -0.0),
        _Numbers(None, None),
        _Numbers(7, 1e-5),
    ]


class _Place(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str | None, Label("name")]
    n: Annotated[int, Label("n")]


class _Spaced(msgspec.Struct, frozen=True, gc=False):
    n: Annotated[int, Label("a number")]


@pytest.mark.parametrize(
    ("row", "body", "message"),
    [
        (_Place, b"name,n\nPlace a,5\nPlace b, 6\n", r"the 'n' cell ' 6' is not a whole number: row 3"),
        (_Place, b"name,n\nPlace\ta,5\nPlace b,\t6\n", r"the 'n' cell '\\t6' is not a whole number: row 3"),
        (_Place, b'name,n\n"a, b c",1\nd, 2\n', r"the 'n' cell ' 2' is not a whole number: row 3"),
        (_Spaced, b"a number\n 5\n", r"the 'a number' cell ' 5' is not a whole number: row 2"),
    ],
    ids=["beside text with spaces", "beside text with tabs", "beside a quoted cell", "under a heading with a space"],
)
def test_a_padded_number_beside_blanks_in_other_cells_raises(
    row: type[msgspec.Struct], body: bytes, message: str
) -> None:
    with pytest.raises(ReadError, match=f"^{message}$"):
        fr.Reader(row, fr.Csv()).rows(body)


def test_a_zero_beside_an_exponent_in_text_reads() -> None:
    class Noted(msgspec.Struct, frozen=True, gc=False):
        name: Annotated[str, Label("name")]
        f: Annotated[float, Label("f")]

    assert fr.Reader(Noted, fr.Csv()).rows(b"name,f\nsee e-1,0\n") == [Noted("see e-1", 0.0)]


def test_a_padded_cell_in_a_long_table_raises_too() -> None:
    class Keyed(msgspec.Struct, frozen=True, gc=False):
        day: Annotated[dt.date, Label("date"), Format("%Y-%m-%d")]
        contract: str
        volume: int | None

    # the error names the value field, and the line
    reader = fr.Reader(Keyed, fr.Csv(), shape=fr.Long(keys=re.compile(r"VX[0-9]")))
    with pytest.raises(ReadError, match=r"^the 'volume' cell ' 2' is not a whole number: row 2$"):
        reader.rows(b"date,VX1,VX2\n2024-10-14,1, 2\n")


class _Held(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    held: Annotated[bool, Label("Held")]


@pytest.mark.parametrize("word", ["True", "TRUE", "1", "yes"])
def test_a_csv_boolean_is_true_or_false_exactly(word: str) -> None:
    reader = fr.Reader(_Held, fr.Csv())
    assert reader.rows(b"Name,Held\na,true\nb,false\n") == [_Held("a", held=True), _Held("b", held=False)]
    with pytest.raises(ReadError, match=f"^the 'Held' cell '{word}' is not a true or false: row 3$"):
        reader.rows(f"Name,Held\na,true\nb,{word}\n".encode())


def test_a_flag_s_cell_is_one_of_its_words_and_one_among_few_distinct_cells_is_named_by_its_line() -> None:
    class Open(msgspec.Struct, frozen=True, gc=False):
        open: Annotated[bool, Label("Open"), Flag(true="Y", false="N")]

    reader = fr.Reader(Open, fr.Csv())
    assert reader.rows(b"Open\nY\nN\n") == [Open(open=True), Open(open=False)]
    with pytest.raises(ReadError, match=r"^the 'Open' cell 'y' is not 'Y' or 'N': row 4$"):
        reader.rows(b"Open\nY\nN\ny\n")
    # A column of few distinct cells is typed a cell once, then whole again to name the row of the one refused.
    with pytest.raises(ReadError, match=r"^the 'Open' cell 'y' is not 'Y' or 'N': row 7$"):
        reader.rows(b"Open\nY\nY\nY\nY\nN\ny\n")


def test_a_literal_of_whole_numbers_reads_as_ints_and_refuses_another_value() -> None:
    class Coded(msgspec.Struct, frozen=True, gc=False):
        code: Annotated[Literal[1, 2] | None, Label("k")]

    reader = fr.Reader(Coded, fr.Csv())
    assert reader.frame(b"k\n1\n").schema == {"code": pl.Int64}
    assert reader.rows(b'k\n1\n""\n2\n') == [Coded(1), Coded(None), Coded(2)]
    with pytest.raises(ReadError, match=r"^the 'k' cell 3 is not one of its values \[1, 2\]: row 3$"):
        reader.rows(b"k\n1\n3\n")


def test_text_outside_a_literal_s_values_is_refused_by_every_reader() -> None:
    class Lettered(msgspec.Struct, frozen=True, gc=False):
        letter: Annotated[Literal["A", "B"], Label("k")]

    assert fr.Reader(Lettered, fr.Csv()).rows(b"k\nA\nB\n") == [Lettered("A"), Lettered("B")]
    message = r"^the 'k' cell 'Z' is not one of its values \['A', 'B'\]: row {}$"
    with pytest.raises(ReadError, match=message.format(2)):
        fr.Reader(Lettered, fr.Csv()).rows(b"k\nZ\n")
    with pytest.raises(ReadError, match=message.format(4)):
        fr.Reader(Lettered, fr.Csv(), table=fr.Cut()).rows(b"k\nA\n\nZ\n")
    with pytest.raises(ReadError, match=message.format(3)):
        fr.Reader(Lettered, fr.Sheet(), table=fr.Cut()).rows(workbook({"S": [["k"], ["A"], ["Z"]]}))


class _Dated(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Label("d"), Format("%m/%d/%y")]


class _Month(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Label("d"), Format("%b-%y")]


class _Zoned(msgspec.Struct, frozen=True, gc=False):
    at: Annotated[dt.datetime, Label("d"), Format("%m/%d/%y %H:%M", time_zone="America/New_York")]


@pytest.mark.parametrize("year", ["68", "69", "70"])
def test_a_two_digit_year_of_a_date_and_a_period_reads_as_strptime_reads_it(year: str) -> None:
    expected = dt.datetime.strptime(f"01/02/{year}", "%m/%d/%y").date()
    assert fr.Reader(_Dated, fr.Csv()).rows(f"d\n01/02/{year}\n".encode()) == [_Dated(expected)]
    assert fr.Reader(_Month, fr.Csv()).rows(f"d\nJan-{year}\n".encode()) == [_Month(expected.replace(day=1))]


def test_a_two_digit_year_of_a_time_in_a_zone_reads_as_strptime_reads_it_too() -> None:
    (row,) = fr.Reader(_Zoned, fr.Csv()).rows(b"d\n01/02/69 10:00\n")
    assert (row.at.year, row.at.hour, str(row.at.tzinfo)) == (1969, 10, "America/New_York")


def test_a_time_that_is_no_one_moment_in_its_zone_raises() -> None:
    class Local(msgspec.Struct, frozen=True, gc=False):
        at: Annotated[dt.datetime, Label("AT"), Format("%m/%d/%Y %H:%M", time_zone="America/New_York")]

    for cell in ("11/01/2026 01:30", "03/08/2026 02:30"):  # the hour the clocks repeat, and the one they skip
        with pytest.raises(ReadError, match=r"^the 'AT' column holds a time that is no one moment in its zone: "):
            fr.Reader(Local, fr.Csv()).rows(f"AT\n{cell}\n".encode())


def _built(annotation: object) -> fr.Reader[msgspec.Struct]:
    return fr.Reader(msgspec.defstruct("Row", [("x", annotation)]), fr.Csv())


@pytest.mark.parametrize(
    ("annotation", "message"),
    [
        (Annotated[int | str, Label("x")], r"^the field 'x': the type int \| str is a union of .*, and a column holds"),
        (Annotated[Literal[True, False], Label("x")], r"^the field 'x': the Literal \[True, False\] is not of whole"),
        (Annotated[Literal[1, "a"], Label("x")], r"^the field 'x': the Literal \[1, 'a'\] is not of whole numbers"),
        (
            typing.cast("typing.Any", Annotated)[typing.cast("typing.Any", Literal)[1.5], Label("x")],  # no type form
            r"^the field 'x': the Literal \[1\.5\] is not of whole numbers alone nor of text alone",
        ),
        (Annotated[dt.timedelta, Label("x")], r"^the field 'x' is a timedelta, which no column reads$"),
    ],
    ids=["a union", "booleans", "mixed", "floats", "a timedelta"],
)
def test_a_field_no_column_reads_is_refused_when_built(annotation: object, message: str) -> None:
    with pytest.raises(LayoutError, match=message):
        _built(annotation)


@pytest.mark.parametrize(
    ("annotation", "message"),
    [
        (Annotated[str, Label("x"), Flag(true="Y", false="N")], r"^the field 'x' is no boolean, so it takes no Flag$"),
        (
            Annotated[bool, Label("x"), Flag(true="Y", false="Y")],
            r"^the field 'x''s Flag writes true and false both as 'Y'",
        ),
        (
            Annotated[int, Label("x"), msgspec.Meta(pattern="[0-9]+")],
            r"^the field 'x' is no text, so its Meta takes no ",
        ),
    ],
    ids=["a flag on text", "a flag of one word", "a pattern on a number"],
)
def test_a_marker_its_field_cannot_take_is_refused_when_built(annotation: object, message: str) -> None:
    with pytest.raises(LayoutError, match=message):
        _built(annotation)


@pytest.mark.parametrize(
    ("annotation", "kind"),
    [
        (Annotated[str, Label("x"), Label("y")], "Label"),
        (Annotated[dt.date, Label("x"), Format("%Y-%m-%d"), Format("%m/%d/%Y")], "Format"),
        (Annotated[bool, Label("x"), Flag(true="Y", false="N"), Flag(true="T", false="F")], "Flag"),
        (Annotated[str, Label("x"), AsWritten(), AsWritten()], "AsWritten"),
        (Annotated[str, Label("x"), fr.Span(0, 1), fr.Span(1, 2)], "Span"),
    ],
    ids=["Label", "Format", "Flag", "AsWritten", "Span"],
)
def test_a_marker_given_twice_is_refused_when_built(annotation: object, kind: str) -> None:
    # The first alone was read: a second Label is no other word for the label (its alternatives are), nor a second
    # Format another format.
    with pytest.raises(
        LayoutError, match=rf"^the field 'x' is marked {kind} 2 times, and a field takes each marker once$"
    ):
        _built(annotation)


class _OnlyNumbered(msgspec.Struct, frozen=True, gc=False):
    row: Annotated[int, fr.Numbered(of="file")]


class _OnlyGiven(msgspec.Struct, frozen=True, gc=False):
    a: Annotated[str, Label("a")]


class _OnlyCelled(msgspec.Struct, frozen=True, gc=False):
    a: Annotated[str, fr.Cell("A1")]


@pytest.mark.parametrize(
    ("row", "format", "table", "source"),
    [
        (_OnlyNumbered, fr.Csv(), fr.Header(), None),
        (_OnlyNumbered, fr.Csv(), fr.Preamble(), None),
        (_OnlyGiven, fr.Csv(), fr.Given({"a": "x"}, table=fr.Preamble()), None),
        (_OnlyGiven, fr.Csv(), fr.Given({"a": "x"}, table=fr.Headerless()), None),
        (_OnlyGiven, fr.Csv(), fr.Header(), fr.Zip(re.compile(r"(?P<a>\w+)\.csv"), every=True)),
        (_OnlyCelled, fr.Sheet(), fr.Header(), None),
    ],
    ids=["numbered, Header", "numbered, Preamble", "given, Preamble", "given, Headerless", "a part's name", "a Cell"],
)
def test_a_struct_of_no_field_a_table_s_cells_hold_is_refused_when_built(
    row: type[msgspec.Struct],
    format: fx.Parser,  # noqa: A002 (the stage's name)
    table: fx.TableFinder,
    source: fx.Source | None,
) -> None:
    # Every read would refuse its rows (Preamble's raised IndexError), as the cells hold no column of a field.
    with pytest.raises(LayoutError, match=rf"^no field of {row.__name__} is read from a cell of its table: each is "):
        fr.Reader(row, format, table=table, source=source)


_NOT_WRITTEN = r"^the field 'x''s Format '{}' is no {} polars reads and writes: "
_NOT_READ = r"^the field 'x''s Format '{}' does not read back the {} it writes, '{}'$"
_PERIOD = r"writes no day, so it writes a period: %Y \(or %y\) and at most one of"


@pytest.mark.parametrize(
    ("annotation", "message"),
    [
        (
            Annotated[dt.datetime, Label("x"), Format("%Y-%m-%d %H:%M", time_zone="Not/AZone")],
            r"^the field 'x''s Format names the zone 'Not/AZone', which is no zone polars knows$",
        ),
        (Annotated[dt.date, Label("x"), Format("%Y-%m-%d %H:%M")], _NOT_WRITTEN.format("%Y-%m-%d %H:%M", "date")),
        (Annotated[dt.date, Label("x"), Format("%Y-%m-%d %I %p")], _NOT_WRITTEN.format("%Y-%m-%d %I %p", "date")),
        (Annotated[dt.date, Label("x"), Format("%Y-%m-%d %S")], _NOT_WRITTEN.format("%Y-%m-%d %S", "date")),
        (Annotated[dt.time, Label("x"), Format("%H:%M %Y")], _NOT_WRITTEN.format("%H:%M %Y", "time of day")),
        *(
            (
                Annotated[dt.datetime, Label("x"), Format(written, time_zone=zone)],
                rf"^the field 'x''s Format '{written}' writes a zone in its cells, which no time is read in exactly",
            )
            for written in ("%Y-%m-%d %H:%M%z", "%Y-%m-%d %H:%M %:z", "%Y-%m-%d %H:%M %Z")
            for zone in (None, "UTC")
        ),
        (
            Annotated[dt.date, Label("x"), Format("%Y", time_zone="UTC")],
            r"^the date field 'x' has no time, so its Format takes no zone$",
        ),
        (
            Annotated[dt.time, Label("x"), Format("%H:%M", time_zone="UTC")],
            r"^the time-of-day field 'x' has no date, so its Format takes no zone$",
        ),
        (
            Annotated[dt.date, Label("x"), Format("%Y-%m-%d", end=True)],
            r"^the field 'x' is no period, so its Format '%Y-%m-%d' has no end$",
        ),
        (
            Annotated[dt.datetime, Label("x"), Format("%YQ%q")],
            r"^the field 'x' is no date, so its Format '%YQ%q' writes no quarter$",
        ),
        (Annotated[dt.date, Label("x"), Format("%YQ%q %m")], r"^the date format '%YQ%q %m' " + _PERIOD),
        (Annotated[dt.date, Label("x"), Format("%Y", alternatives=("%Y%yQ%q",))], r"^the date format '%Y%yQ%q' "),
        (Annotated[dt.date, Label("x"), Format("%m")], r"^the date format '%m' " + _PERIOD),
        (Annotated[dt.time, Label("x"), Format("%M:%S")], _NOT_READ.format("%M:%S", "time of day", "04:05")),
        (Annotated[dt.date, Label("x"), Format("%d %b")], _NOT_READ.format("%d %b", "date", "02 Jan")),
        (
            Annotated[dt.datetime, Label("x"), Format("%a %d %b %H:%M:%S.%f")],
            _NOT_READ.format("%a %d %b %H:%M:%S.%f", "time", "Sun 02 Jan 03:04:05.678901"),
        ),
    ],
)
def test_a_format_its_field_is_not_written_in_is_refused_when_built(annotation: object, message: str) -> None:
    with pytest.raises(LayoutError, match=message):
        _built(annotation)


@pytest.mark.parametrize(
    ("written_as", "value"),
    [
        ("%Y-%m-%d %H:%M:%S.%f", dt.datetime(2026, 1, 2, 12, 0, 0, 500)),
        ("%Y-%m-%d %H:%M:%S.%f", dt.datetime(2026, 1, 2, 12, 0, 0, 500_000)),
        ("%Y%m%d%H%M%S%f", dt.datetime(2026, 1, 2, 12, 0, 0, 123_456)),
        ("%H:%M:%S.%f", dt.time(9, 30, 0, 1)),
    ],
)
def test_a_fraction_of_a_second_is_read_as_python_writes_it(written_as: str, value: dt.datetime | dt.time) -> None:
    annotation = (
        Annotated[dt.time, Label("x"), Format(written_as)]
        if isinstance(value, dt.time)
        else Annotated[dt.datetime, Label("x"), Format(written_as)]
    )
    reader = _built(annotation)
    assert reader.frame(f"x\n{value.strftime(written_as)}\n".encode())["x"].to_list() == [value]


@pytest.mark.parametrize("cell", ["2026-01-02 12:00:00.5", "2026-01-02 12:00:00.500000000", "2026-01-02 12:00:00"])
def test_a_fraction_python_does_not_write_is_refused(cell: str) -> None:
    reader = _built(Annotated[dt.datetime, Label("x"), Format("%Y-%m-%d %H:%M:%S.%f")])
    with pytest.raises(ReadError) as caught:
        reader.rows(f"x\n{cell}\n".encode())
    assert str(caught.value) == f"the 'x' cell {cell!r} is not a time written %Y-%m-%d %H:%M:%S.%f: row 2"


@pytest.mark.filterwarnings("ignore::polars.exceptions.ChronoFormatWarning")  # polars warns of any %f text
def test_a_literal_percent_before_an_f_is_text() -> None:
    reader = _built(Annotated[dt.date, Label("x"), Format("%Y-%m-%d %%f")])
    assert reader.frame(b"x\n2026-01-02 %f\n")["x"].to_list() == [dt.date(2026, 1, 2)]


def test_a_literal_percent_before_a_z_is_text() -> None:
    reader = _built(Annotated[dt.date, Label("x"), Format("%Y-%m-%d %%z")])
    assert reader.frame(b"x\n2026-01-02 %z\n")["x"].to_list() == [dt.date(2026, 1, 2)]


def test_a_bare_date_is_iso_8601_s_where_7x_needed_its_format() -> None:
    class Undated(msgspec.Struct, frozen=True, gc=False):
        day: Annotated[dt.date, Label("Day")]

    assert fr.Reader(Undated, fr.Csv()).rows(b"Day\n2026-01-02\n") == [Undated(dt.date(2026, 1, 2))]


class _Count(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    count: Annotated[int, Label("N")]


@pytest.mark.parametrize(
    ("body", "header_row", "row"),
    [
        (b"Name,N\na,1\n\nb,x\n", 1, 4),
        (b"title\n\nName,N\na,1\nb,x\n", 3, 5),
        (b'Name,N\n"a\nb",1\nc,x\n', 1, 4),  # the line the row opens on, not its place in the grid
    ],
    ids=["a blank row", "a title over the header", "a quoted line break"],
)
def test_a_grid_s_mistyped_cell_is_named_by_the_file_s_row(body: bytes, header_row: int, row: int) -> None:
    with pytest.raises(ReadError, match=f"^the 'N' cell 'x' is not a whole number: row {row}$"):
        fr.Reader(_Count, fr.Csv(), table=fr.Cut(header_row=header_row)).rows(body)


def test_a_sheet_s_cell_is_named_by_the_sheet_s_row() -> None:
    # a text cell in a number's column is refused as no number cell
    body = workbook({"S": [["title"], [None], ["Name", "N"], ["a", 1], [None], ["b", "x"]]})
    with pytest.raises(ReadError, match=r"^the 'N' cell 'x' is not a number cell: row 6$"):
        fr.Reader(_Count, fr.Sheet(), table=fr.Cut(header_row=3)).rows(body)


def _biff_record(kind: int, row: int, column: int, value: bytes) -> bytes:
    body = struct.pack("<HHH", row, column, 0) + value
    return struct.pack("<HH", kind, len(body)) + body


def _biff_text(row: int, column: int, label: str) -> bytes:
    return _biff_record(0x0204, row, column, struct.pack("<H", len(label)) + label.encode("latin-1"))


def test_a_biff_sheet_s_cell_is_named_by_the_sheet_s_row() -> None:
    # A BIFF3 worksheet: its BOF, a header, row 2, row 3 empty, row 4 holding text in the whole-number column.
    cells = [_biff_text(0, 0, "Name"), _biff_text(0, 1, "N"), _biff_text(1, 0, "a")]
    cells += [_biff_record(0x0203, 1, 1, struct.pack("<d", 1)), _biff_text(3, 0, "b"), _biff_text(3, 1, "x")]
    bof = struct.pack("<HH", 0x0209, 6) + struct.pack("<HHH", 0, 0x10, 0)
    body = bof + b"".join(cells) + struct.pack("<HH", 0x000A, 0)
    with pytest.raises(ReadError, match=r"^the 'N' cell 'x' is not a number cell: row 4$"):
        fr.Reader(_Count, fr.Sheet(blank_rows="drop")).rows(body)


class _Measured(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name"), msgspec.Meta(pattern=r"^[a-z]+$")]
    rate: Annotated[float, Label("Rate")]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"Name,Rate\na,1\n\nb,\n", r"^the \['Rate'\] columns have an empty cell.*: row 4$"),
        (b"Name,Rate\na,1\n\nb,nan\n", r"^the \['Rate'\] column holds NaN or an infinity.*: row 4$"),
        (b"Name,Rate\na,1\n\nB,2\n", r"^the 'Name' cell 'B' is not a match for '\^\[a-z\]\+\$': row 4$"),
    ],
    ids=["empty", "NaN", "pattern"],
)
def test_a_grid_s_frame_checks_name_the_file_s_row(body: bytes, message: str) -> None:
    with pytest.raises(ReadError, match=message):
        fr.Reader(_Measured, fr.Csv(), table=fr.Cut()).rows(body)


def test_a_grid_s_cleaned_cell_is_named_by_the_file_s_row() -> None:
    # the cleaned cell is typed as its field's number
    reader = fr.Reader(_Count, fr.Csv(), table=fr.Cut(header_row=3), cells=[fr.Thousands()])
    with pytest.raises(ReadError, match=r"^the 'N' cell '1,00' is not a whole number: row 5$"):
        reader.rows(b't\n\nName,N\nx,"1,000"\ny,"1,00"\n')


def test_a_shared_reader_names_each_read_s_own_row() -> None:
    reader = fr.Reader(_Count, fr.Csv(), table=fr.Cut())
    assert reader.rows(b"Name,N\n\n\na,1\n") == [_Count("a", 1)]
    with pytest.raises(ReadError, match=r"row 2$"):
        reader.rows(b"Name,N\nb,x\n")


def test_an_empty_cell_and_a_nan_name_the_header_s_label() -> None:
    class Rated(msgspec.Struct, frozen=True, gc=False):
        rate: Annotated[float, Label("Rate")]
        code: Annotated[str, Label("Series Code")]

    with pytest.raises(ReadError, match=r"^the \['Series Code'\] columns have an empty cell"):
        fr.Reader(Rated, fr.Csv()).rows(b"Rate,Series Code\n1,\n")
    with pytest.raises(ReadError, match=r"^the \['Rate'\] column holds NaN"):
        fr.Reader(Rated, fr.Csv()).rows(b"Rate,Series Code\nNaN,A\n")
    with pytest.raises(ReadError, match=r"^the \['Volume'\] columns have an empty cell"):
        fr.Reader(_Volume, fr.Csv(), table=fr.Header(header=fr.Named())).rows(b"Symbol,Volume\nA,\n")


class _Words(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str | None, Label("Name")]
    count: Annotated[int | None, Label("N")]
    note: Annotated[str, Label("Note"), AsWritten()]


def test_a_cleaned_cell_that_is_a_word_for_none_holds_none_and_without_the_words_is_its_text() -> None:
    padded = fr.Reader(_Words, fr.Csv(separator="|"), cells=[fr.Padded()], null_values=["NA", "--"])
    assert padded.rows(b"Name|N|Note\n NA |--|NA\nx| 2 |y\n") == [_Words(None, None, "NA"), _Words("x", 2, "y")]
    with pytest.raises(ReadError, match=r"^the 'N' cell '--' is not a whole number: row 2$"):
        fr.Reader(_Words, fr.Csv(separator="|"), cells=[fr.Padded()]).rows(b"Name|N|Note\nNA|--|x\n")
    for table in (None, fr.Cut()):
        reader = fr.Reader(_Words, fr.Csv(), table=table, null_values=["NA"])
        assert reader.rows(b"Name,N,Note\nNA,NA,x\n") == [_Words(None, None, "x")]


def test_a_padded_or_a_quoted_word_for_none_holds_none() -> None:
    class Text(msgspec.Struct, frozen=True, gc=False):
        a: Annotated[str | None, Label("A")]
        b: Annotated[str | None, Label("B")]

    padded = fr.Reader(Text, fr.Csv(), cells=[fr.Padded()], null_values=["NA"])
    assert padded.rows(b"A,B\n NA ,x\nNA,y\n") == [Text(None, "x"), Text(None, "y")]
    assert fr.Reader(Text, fr.Csv(), null_values=["NA"]).rows(b'A,B\n"NA",x\n') == [Text(None, "x")]


def test_a_given_value_is_typed_as_its_field_not_coerced() -> None:
    class Coded(msgspec.Struct, frozen=True, gc=False):
        code: int
        name: Annotated[str, Label("Name")]

    assert fr.Reader(Coded, fr.Csv(), table=fr.Given({"code": "3"})).rows(b"Name\na\n") == [Coded(3, "a")]
    with pytest.raises(LayoutError, match=r"^the 'code' value '3\.7' of the given values is not a whole number$"):
        fr.Reader(Coded, fr.Csv(), table=fr.Given({"code": "3.7"}))  # refused when built: every read would refuse it


def test_a_csv_splits_by_any_one_character_and_takes_a_quote_of_one() -> None:
    # a separator is any one character, of however many bytes
    class Pair(msgspec.Struct, frozen=True, gc=False):
        a: str
        b: str

    assert fr.Reader(Pair, fr.Csv(separator="é")).rows("aéb\nxéy\n".encode()) == [Pair("x", "y")]
    with pytest.raises(LayoutError, match=r"^the Csv quote is \"''\", not one character that ends no line$"):
        fr.Csv(quote="''")


# --- SDMX -------------------------------------------------------------------------------------------------------------


_MANY = sdmx.message(*[sdmx.one(f"S{n}".encode(), sdmx.TWO) for n in range(2000)])


def test_a_message_cut_short_is_named_where_it_ends() -> None:
    body = sdmx.message(sdmx.GOOD).replace(b"><", b">\n  <")[:-20]
    line, column = body.count(b"\n") + 1, len(body.rpartition(b"\n")[2]) + 1
    with pytest.raises(TruncatedFileError) as caught:
        _observations().frame(body)
    assert str(caught.value) == f"the body is not well-formed XML: it ends inside a tag, line {line}, column {column}"


def test_a_message_holding_too_much_outside_its_series_raises_as_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flatread._stages._LOOSE", 1 << 16)
    header = b"<message:Header>" + b"<h/>" * (1 << 16) + b"</message:Header>"
    body = sdmx.message(sdmx.GOOD).replace(b"><x:DataSet", b">" + header + b"<x:DataSet", 1)
    stray = sdmx.message(b"<x:note>" + b"<h/>" * (1 << 16) + b"</x:note>", sdmx.GOOD)
    for held in (body, stray):
        with pytest.raises(ReadError, match=r"^the body holds over 65536 bytes outside its series$"):
            _observations().frame(held)
    assert len(_MANY) > 1 << 18  # far past it, all of it series
    assert len(_observations().rows(_MANY)) == 4000


def test_a_stray_element_between_series_is_named_by_its_tag_alone() -> None:
    body = sdmx.message(b"<x:note>" + b"<h/>" * 1000 + b"</x:note>", sdmx.GOOD)
    with pytest.raises(
        UnknownLayoutError, match=r"^in the D data set, the body holds <\{urn:x\}note> where a series should be$"
    ):
        _observations().frame(body)


def test_a_series_whose_prefix_no_namespace_binds_is_other_than_series() -> None:
    body = sdmx.message(sdmx.GOOD).replace(
        b"<x:DataSet", b'<x:DataSet id="E">' + sdmx.GOOD + b"</x:DataSet><x:DataSet", 1
    )
    with pytest.raises(UnknownLayoutError, match=r"^in the E data set, the body holds other than series$"):
        _observations().frame(body)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            sdmx.message(sdmx.one(b"S1", sdmx.TWO + sdmx.NOTE % b"T", note=b"")),
            r"^a series of the D data set of the body holds other than its annotations and observations$",
        ),
        (
            sdmx.message(sdmx.one(b"S1", sdmx.TWO.replace(b"/>", b' OBS_CONF="F"/>', 1))),
            r"of the D data set of the body carries other than \['TIME_PERIOD', 'OBS_VALUE', 'OBS_STATUS'\]$",
        ),
    ],
    ids=["annotations after its observations", "an observation's attribute of no field"],
)
def test_a_series_the_observations_cannot_read_raises(body: bytes, message: str) -> None:
    with pytest.raises(UnknownLayoutError, match=message):
        _observations().frame(body)


def test_a_fault_of_a_message_s_xml_is_named_where_its_node_starts() -> None:
    # The text starts in one of the read's chunks (64 KiB each) and the character it is refused for stands in the next.
    head = b"<message:Header>\n" + b"a" * 70_000 + b"\x01</message:Header>"
    body = sdmx.message(sdmx.GOOD).replace(b"><x:DataSet", b">\n" + head + b"<x:DataSet", 1)
    at = body.index(b"<message:Header>") + len(b"<message:Header>")
    line, column = body[:at].count(b"\n") + 1, at - body.rfind(b"\n", 0, at)
    with pytest.raises(ReadError) as caught:
        _observations().frame(body)
    words = f"the character U+0001, which XML refuses, line {line}, column {column}"
    assert (type(caught.value), str(caught.value)) == (ReadError, f"the body is not well-formed XML: {words}")


def test_a_message_cut_short_is_truncated() -> None:
    with pytest.raises(TruncatedFileError, match=r"^the body is not well-formed XML: it ends inside a tag, line 1, "):
        _observations().frame(sdmx.message(sdmx.GOOD)[:-20])


@pytest.mark.parametrize(
    ("body", "error", "message"),
    [
        (
            b"<!DOCTYPE message:MessageGroup>\n" + sdmx.message(sdmx.GOOD),
            ReadError,
            "the body declares a document type, which no SDMX message does: its DTD is not read",
        ),
        (
            b"<!DOCTYPE m [<!ATTLIST x:Obs OBS_VALUE NMTOKEN #IMPLIED>]>" + sdmx.message(sdmx.GOOD),
            ReadError,
            "the body declares a document type, which no SDMX message does: its DTD is not read",
        ),
        (
            b'<?xml version="1.0" encoding="ISO-8859-1"?>' + sdmx.message(sdmx.GOOD),
            EncodingError,
            "the body declares the encoding 'ISO-8859-1': an SDMX message is read in UTF-8 alone",
        ),
        (
            sdmx.message(sdmx.GOOD).decode().encode("utf-16"),
            EncodingError,
            "the body is not well-formed XML: bytes that are not UTF-8, line 1, column 1",
        ),
    ],
    ids=["a document type", "one typing an attribute", "another encoding", "UTF-16"],
)
def test_a_message_of_a_dtd_or_in_another_encoding_than_utf8_is_refused(
    body: bytes, error: type[ReadError], message: str
) -> None:
    # A DTD's entities and attribute types change what a message reads as (lxml normalized an NMTOKEN's spaces), and
    # SDMX-ML declares none; UTF-8 is SDMX-ML's encoding.
    with pytest.raises(error) as caught:
        _observations().frame(body)
    assert (type(caught.value), str(caught.value)) == (error, message)


@pytest.mark.parametrize("body", [b"", b" \r\n\t ", b"\xef\xbb\xbf\n"], ids=["empty", "blank", "a byte order mark"])
def test_a_message_of_nothing_but_whitespace_is_an_empty_body(body: bytes) -> None:
    with pytest.raises(EmptyBodyError) as caught:
        _observations().frame(body)
    assert (type(caught.value), str(caught.value)) == (EmptyBodyError, "the body is empty")
    with pytest.raises(EmptyBodyError) as caught:
        _observations(fr.Zip(re.compile(r"[^/]*\.xml"))).frame(_zip(("T.xml", body)))
    assert (str(caught.value), caught.value.member) == ("T.xml is empty", "T.xml")


def test_a_zipped_message_whose_member_will_not_inflate_raises_naming_it() -> None:
    body = bytearray(_zip(("T.xml", sdmx.message(*[sdmx.one(f"S{n}".encode(), sdmx.TWO) for n in range(50)]))))
    body[60] ^= 0xFF
    with pytest.raises(CorruptArchiveError, match=r"^the zip's 'T\.xml' will not inflate") as raised:
        _observations(fr.Zip(re.compile(r"[^/]*\.xml"))).frame(bytes(body))
    assert raised.value.member == "T.xml"


@pytest.mark.parametrize("method", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2, zipfile.ZIP_DEFLATED])
def test_a_zipped_message_damaged_past_its_start_raises_as_it_is_parsed(method: int) -> None:
    body = bytearray(_zip(("T.xml", _MANY), method=method))
    start, end = 30 + len("T.xml"), body.find(b"PK\x01\x02")  # the member's data, between its header and the directory
    at = (start + end) // 2
    body[at:end] = b"\xff" * (end - at)  # its first half inflates and parses, its second will not inflate
    with pytest.raises(CorruptArchiveError, match=r"^the zip's 'T\.xml' will not inflate"):
        _observations(fr.Zip(re.compile(r"[^/]*\.xml"))).frame(bytes(body))


class _Priced(msgspec.Struct, frozen=True, gc=False):
    """An SDMX-CSV observation: its ``OBS_VALUE`` NaN or an infinity in SDMX's words, and a price, which is neither."""

    key: Annotated[str, Label("KEY")]
    obs_value: Annotated[float | None, Label("OBS_VALUE"), NonFinite(nan="NaN", inf="INF", minus_inf="-INF")]
    price: Annotated[float, Label("PRICE")]


@pytest.mark.parametrize("cell", [b"nan", b"inf", b"-inf", b"1e400"])
def test_only_obs_value_may_be_non_finite(cell: bytes) -> None:
    reader = fr.Reader(_Priced, fr.Csv(final_line_ending=True))
    with pytest.raises(ReadError, match=r"^the \['PRICE'\] column holds NaN or an infinity, which is no number here"):
        reader.frame(b"KEY,OBS_VALUE,PRICE\r\nK,1.5," + cell + b"\r\n")
    rows = reader.rows(b"KEY,OBS_VALUE,PRICE\r\nK,NaN,1\r\nK,INF,2\r\n")
    assert rows[0].obs_value is not None
    assert math.isnan(rows[0].obs_value)
    assert rows[1].obs_value == math.inf


class _Dataflow(msgspec.Struct, frozen=True, gc=False):
    id: Annotated[str, Label("@id")]
    name: Annotated[str, Label("com:Name")]


class _Code(msgspec.Struct, frozen=True, gc=False):
    code_list: Annotated[str, Label("../@id")]
    code: Annotated[str, Label("@value")]
    description: Annotated[str, Label("structure:Description")]


_V21 = (
    b'<mes:Structure xmlns:mes="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"'
    b' xmlns:str="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"'
    b' xmlns:com="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"><mes:Structures><str:Dataflows>'
    b'<str:Dataflow id="EXR"><com:Name>Exchange Rates</com:Name></str:Dataflow>'
    b"</str:Dataflows></mes:Structures></mes:Structure>"
)
_V10 = (
    b'<message:Structure xmlns:message="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/message"'
    b' xmlns:structure="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/structure"><message:CodeLists>'
    b'<structure:CodeList id="CL_FREQ"><structure:Code value="129">'
    b"<structure:Description>Monthly</structure:Description></structure:Code></structure:CodeList>"
    b"</message:CodeLists></message:Structure>"
)
_FLOWS = fr.Reader(
    _Dataflow,
    fr.XmlRecords(
        root="mes:Structure",
        record="mes:Structures/str:Dataflows/str:Dataflow",
        namespaces={
            "mes": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message",
            "str": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure",
            "com": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common",
        },
    ),
)


def test_a_structure_message_reads_one_kind_of_structure_in_its_version_s_namespaces() -> None:
    codes = fr.XmlRecords(
        root="message:Structure",
        record="message:CodeLists/structure:CodeList/structure:Code",
        namespaces={
            "message": "http://www.SDMX.org/resources/SDMXML/schemas/v1_0/message",
            "structure": "http://www.SDMX.org/resources/SDMXML/schemas/v1_0/structure",
        },
    )
    assert _FLOWS.rows(_V21) == [_Dataflow("EXR", "Exchange Rates")]
    assert fr.Reader(_Code, codes).rows(_V10) == [_Code("CL_FREQ", "129", "Monthly")]


def test_a_structure_message_of_the_other_version_raises() -> None:
    with pytest.raises(
        UnknownLayoutError, match=r"^the document's root is <\{http://www\.SDMX\.org/.*\}Structure>, not"
    ):
        _FLOWS.rows(_V10)


# --- XML --------------------------------------------------------------------------------------------------------------


class _Leaf(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]


_ROWS = fr.Reader(_Leaf, fr.Xml(root="rows", record="row"))


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        (b"<rows><row><Name>a</Name></row><row><Name>b", TruncatedFileError),
        (b"<rows><row><Name>a</Name></row></rows", TruncatedFileError),
        (b"<rows><row><Name>\xff</Name></row></rows>", EncodingError),
        (b'<?xml version="1.0" encoding="bogus"?><rows/>', EncodingError),
        (b"<rows><row><Name>a</Other></row></rows>", ReadError),
        (b"<rows><row><Name>\x00</Name></row></rows>", ReadError),
    ],
    ids=["cut inside an element", "cut at its last byte", "bytes", "a charset", "a tag mismatch", "a character"],
)
def test_an_xml_body_cut_or_not_its_encoding_keeps_its_kind_and_any_other_fault_is_a_plain_read_error(
    body: bytes, kind: type[ReadError]
) -> None:
    with pytest.raises(ReadError, match=r"^the body is not well-formed XML: ") as raised:
        _ROWS.rows(body)
    assert type(raised.value) is kind


# --- What a reader refuses when built, and a count it cannot read -----------------------------------------------------


@pytest.mark.parametrize(
    ("table", "stated"),
    [
        (fr.Trailer(re.compile(r"Rows: (?P<count>\d+) at (?P<stamped>\S+)")), "stamped"),
        (fr.Titled([re.compile(r"As of (?P<as_of>\S+)")]), "as_of"),
        (fr.Given({"as_of": "2026-01-02"}), "as_of"),
    ],
    ids=["a trailer's group", "a title's group", "a given value"],
)
def test_a_finder_stating_a_field_the_row_lacks_is_refused_when_built(table: fx.TableFinder, stated: str) -> None:
    with pytest.raises(LayoutError, match=rf"^the table finder states \['{stated}'\], which are no fields of _Volume$"):
        fr.Reader(_Volume, fr.Csv(), table=table)


@pytest.mark.parametrize(
    ("table", "body", "message"),
    [
        (
            fr.Trailer(re.compile(r"Rows: (?P<count>[\d,]+)")),
            b"Symbol,Volume\nA,1\nRows: 1,000\n",
            r"^the trailer's count '1,000' is not a number of rows$",
        ),
        (
            fr.Trailer(re.compile(r"Rows:(?: (?P<count>\d+))?")),
            b"Symbol,Volume\nA,1\nRows:\n",
            r"^the trailer's count None is not a number of rows$",
        ),
        (
            fr.Titled([re.compile(r"(?P<count>\S+) rows")]),
            b"one rows\nSymbol,Volume\nA,1\n",
            r"^the title's count 'one' is not a number of rows$",
        ),
    ],
    ids=["grouped in thousands", "a group that takes no part", "a title's word"],
)
def test_a_count_that_is_no_number_of_rows_is_a_read_error(table: fx.TableFinder, body: bytes, message: str) -> None:
    with pytest.raises(ReadError, match=message) as raised:
        fr.Reader(_Volume, fr.Csv(), table=table).rows(body)
    assert type(raised.value) is ReadError


class _Coded(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[dt.date, Format("%Y%m%d")]
    code: Annotated[str, fr.Span(0, 3)]


def test_a_fixed_width_part_s_name_states_a_field_that_takes_no_span() -> None:
    reader = fr.Reader(
        _Coded, fr.Fixed(), table=fr.Headerless(), source=fr.Zip(re.compile(r"f(?P<day>\d{8})\.txt"), every=True)
    )
    assert reader.rows(_zip(("f20240101.txt", b"ABC\n"))) == [_Coded(dt.date(2024, 1, 1), "ABC")]


def test_a_part_s_name_stating_a_field_of_a_span_is_refused_when_built() -> None:
    class Spanned(msgspec.Struct, frozen=True, gc=False):
        day: Annotated[str, fr.Span(0, 8)]
        code: Annotated[str, fr.Span(8, 11)]

    with pytest.raises(
        LayoutError, match=r"^the source's groups \['day'\] name fields of a Span, which a stated field takes none$"
    ):
        fr.Reader(
            Spanned, fr.Fixed(), table=fr.Headerless(), source=fr.Zip(re.compile(r"f(?P<day>\d{8})\.txt"), every=True)
        )


def test_a_given_value_that_is_no_text_is_refused_when_built() -> None:
    with pytest.raises(LayoutError, match=r"^the given value 3\.7 of 'volume' is no text, its field's cells' kind$"):
        fr.Given({"volume": 3.7})  # ty: ignore[invalid-argument-type] (the value a reader refuses)


def _with(stage: Callable[..., object], **settings: object) -> typing.Any:  # noqa: ANN401 (whichever stage it builds)
    """Return *stage* built with *settings*, a wrong one among them, which a type checker refuses where written."""
    return stage(**settings)


class _Infinite(msgspec.Struct, frozen=True, gc=False):
    value: Annotated[float, NonFinite(inf=1)]  # ty: ignore[invalid-argument-type] (the setting a reader refuses)


class _NumberedBadly(msgspec.Struct, frozen=True, gc=False):
    row: Annotated[int, fr.Numbered(of="zzz")]  # ty: ignore[invalid-argument-type] (the setting a reader refuses)
    symbol: Annotated[str, Label("Symbol")]


@pytest.mark.parametrize(
    ("row", "stages", "message"),
    [
        (
            _Volume,
            {"format": _with(fr.Csv, closing="never")},
            r"^the Csv's closing is 'never', not one of \['always', 'sometimes', None\]$",
        ),
        (_Volume, {"format": _with(fr.Csv, misquoted="yes")}, r"^the Csv's misquoted is 'yes', not a bool$"),
        (
            _Volume,
            {"format": fr.Csv(), "source": _with(fr.Zip, member=_X_CSV, bare="yes")},
            r"^the Zip's bare is 'yes', not a bool$",
        ),
        (
            _Volume,
            {"format": fr.Csv(), "table": _with(fr.Header, strip="yes")},
            r"^the Header's strip is 'yes', not a bool$",
        ),
        (
            _Volume,
            {"format": fr.Csv(), "table": fr.Given({}, table=_with(fr.Cut, full_rows="yes"))},
            r"^the Cut's full_rows is 'yes', not a bool$",
        ),
        (
            _NumberedBadly,
            {"format": fr.Csv()},
            r"^the field 'row''s Numbered's of is 'zzz', not one of \['file', 'table'\]$",
        ),
        (_Infinite, {"format": fr.Csv()}, r"^the field 'value''s NonFinite's inf is 1, not a str or None$"),
        (_Volume, {"format": fr.Csv(), "empty": "yes"}, r"^the Reader's empty is 'yes', not a bool or None$"),
    ],
    ids=[
        "a format's word",
        "a format's flag",
        "a source's flag",
        "a finder's flag",
        "a finder within one",
        "a marker's word",
        "a marker's text",
        "the reader's own flag",
    ],
)
def test_a_setting_its_annotation_does_not_admit_is_refused_when_the_reader_is_built(
    row: type[msgspec.Struct], stages: dict[str, typing.Any], message: str
) -> None:
    with pytest.raises(LayoutError, match=message):
        fr.Reader(row, stages.pop("format"), **stages)


class _KeyedCount(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("name")]
    year: Annotated[str, Label("year")]
    count: Annotated[int, Label("count")]


_KEYED = fr.Reader(
    _KeyedCount,
    fr.Text(universal_newlines=True),
    table=fr.Report(line=re.compile(r"(?P<name>[a-z]+) +(?P<count>.*)"), framing=[re.compile(r"YEARS *(?P<year>.*)")]),
    shape=fr.Keyed(key="year"),
)


@pytest.mark.parametrize(
    ("body", "row"), [(b"a \n", 1), (b"YEARS \na \n", 2)], ids=["no keys stated", "a framing of none"]
)
def test_a_keyed_report_s_row_of_no_keys_and_no_values_is_one_row_of_empty_cells(body: bytes, row: int) -> None:
    # One row, its key and value empty, which its fields refuse: a null and an empty run of cells explode alike.
    empty = (
        r"^the \['year', 'count'\] columns have an empty cell, a short row or no column, and every cell holds a value"
    )
    with pytest.raises(ReadError, match=rf"{empty}: row {row}$"):
        _KEYED.rows(body)


# --- Declared wrong, refused when built: each setting, marker and stage the reader could never read as declared -----


def _exactly(message: str) -> str:
    """Return a pattern that matches *message* alone, as written."""
    return f"^{re.escape(message)}$"


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: fr.Reader(_Volume, fr.Csv(), null_values="ND"),
            "the Reader's null_values is 'ND', not a collection of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), null_values=b"ND"),  # ty: ignore[invalid-argument-type] (refused)
            "the Reader's null_values is b'ND', not a collection of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), table=fr.Header(header=fr.Headers(unread="Filler"))),
            "the Headers' unread is 'Filler', not a collection of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), table=fr.Header(header=fr.Headers(lacking=[(), "volume"]))),
            "the Headers' lacking is ((), 'volume'), not a sequence of collections of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), table=fr.Header(header=fr.Named(blank="Filler"))),
            "the Named's blank is 'Filler', not a collection of str",
        ),
        (
            lambda: fr.Reader(_Long, fr.Csv(), shape=fr.Long(keys=re.compile(r"VX[0-9]"), beside="day")),
            "the Long's beside is 'day', not a collection of str",
        ),
        (
            lambda: fr.Reader(_Obs, _SDMX, shape=fr.Observations(statuses="AM", absent=("",))),
            "the Observations' statuses is 'AM', not a collection of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), source=fr.Transcoded({"cp1252"})),  # ty: ignore[invalid-argument-type]
            "the Transcoded's encodings is {'cp1252'}, not a sequence of str",
        ),
        (
            lambda: _built(Annotated[str, Label("x", alternatives="y")]),  # ty: ignore[invalid-argument-type]
            "the field 'x''s Label's alternatives is 'y', not a tuple of str",
        ),
        (
            lambda: _built(Annotated[dt.date, Label("x"), Format("%m/%d/%Y", alternatives="%-m/%-d/%Y")]),  # ty: ignore[invalid-argument-type]
            "the field 'x''s Format's alternatives is '%-m/%-d/%Y', not a tuple of str",
        ),
    ],
    ids=[
        "the reader's words",
        "bytes",
        "a header rule's labels",
        "a header of a text",
        "a rule's blank labels",
        "a long table's fields",
        "a shape's statuses",
        "a set of encodings, tried in no order",
        "a label's alternatives",
        "a format's alternatives",
    ],
)
def test_a_text_where_a_collection_is_due_is_refused_when_built(build: Callable[[], object], message: str) -> None:
    with pytest.raises(LayoutError, match=_exactly(message)):
        build()


def test_a_collection_of_words_given_as_one_is_read_as_its_words() -> None:
    assert fr.Reader(_Found, fr.Csv(), null_values=("ND",)).rows(b"Name,Value,Note\nA,ND,N\n") == [
        _Found("A", None, "N")
    ]
    listed = Annotated[dt.date, Label("x"), Format("%m/%d/%Y", alternatives=["%-m/%-d/%Y"])]  # ty: ignore[invalid-argument-type] (a list, held as its tuple)
    assert _built(listed).frame(b"x\n1/2/2026\n")["x"].to_list() == [dt.date(2026, 1, 2)]


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: fr.Reader(_Volume, fr.Csv(), table=_with(fr.Trailer, pattern=r"Rows: (?P<count>\d+)")),
            r"the Trailer's pattern is 'Rows: (?P<count>\\d+)', not a compiled pattern of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), table=fr.Given({}, table=_with(fr.Trailer, pattern="Rows"))),
            "the Trailer's pattern is 'Rows', not a compiled pattern of str",
        ),
        (
            lambda: fr.Reader(_Volume, fr.Csv(), table=_with(fr.Titled, titles=["Title"])),
            "the Titled's titles is ('Title',), not a sequence of compiled patterns of str",
        ),
        (
            lambda: fr.Reader(_Long, fr.Csv(), shape=_with(fr.Long, keys=r"VX[0-9]")),
            "the Long's keys is 'VX[0-9]', not a compiled pattern of str",
        ),
        (
            lambda: fr.Reader(_Volume, _with(fr.HtmlRecords, record="p", heading="h2", heading_pattern=r"(?P<y>\d)")),
            r"the HtmlRecords' heading_pattern is '(?P<y>\\d)', not a compiled pattern of str or None",
        ),
        (lambda: _with(fr.Keyed, cell=r"\S+"), r"the Keyed's cell is '\\S+', not a compiled pattern of str"),
        (
            lambda: fr.Reader(_Volume, _with(fr.Sheet, sheet=re.compile(b"Sheet1"))),
            "the Sheet's sheet is re.compile(b'Sheet1'), not a str or int or compiled pattern of str or None",
        ),
    ],
    ids=[
        "a trailer's",
        "a trailer's under a given",
        "a title's",
        "a long table's keys",
        "a heading's",
        "a cell's",
        "bytes",
    ],
)
def test_a_pattern_that_is_no_compiled_one_of_str_is_refused_when_built(
    build: Callable[[], object], message: str
) -> None:
    with pytest.raises(LayoutError, match=_exactly(message)):
        build()


@pytest.mark.parametrize(
    ("annotation", "message"),
    [
        (Annotated[str, _with(Label, text=1)], "the field 'x''s Label's text is 1, not a str"),
        (Annotated[dt.date, _with(Format, format=5)], "the field 'x''s Format's format is 5, not a str"),
        (Annotated[bool, _with(Flag, true=True, false=False)], "the field 'x''s Flag's true is True, not a str"),
        (Annotated[str, _with(fr.Span, start="0", end=3)], "the field 'x''s Span's start is '0', not an int"),
        (
            Annotated[dt.date, Label("x"), _with(fr.Joined, label=2), Format("%B %Y")],
            "the field 'x''s Joined's label is 2, not a str",
        ),
        (Annotated[str, _with(fr.Cell, address=1)], "the field 'x''s Cell's address is 1, not a str"),
        (Annotated[str, _with(fr.Annotation, type=3)], "the field 'x''s Annotation's type is 3, not a str"),
    ],
    ids=["a label", "a format", "a flag", "a span", "a joined label", "a cell", "an annotation"],
)
def test_a_marker_s_setting_its_annotation_does_not_admit_is_refused_when_built(
    annotation: object, message: str
) -> None:
    with pytest.raises(LayoutError, match=_exactly(message)):
        _built(annotation)


class _NoRecords:
    def records(self, lines: object, layout: object, read: object) -> list[dict[str, str]]:
        del lines, layout, read
        return []


class _Text(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]


@pytest.mark.parametrize(
    ("row", "format"),
    [
        (_Text, fr.Xml(root="Root", record="Rec")),
        (_Text, fr.XmlRecords(root="Root", record="Rec")),
        (_Obs, _SDMX),
        (_Text, fr.Html()),
        (_Text, fr.HtmlRecords(record="p")),
        (_Text, fr.Sheet()),
        (_Text, fr.Pdf(_NoRecords())),
        (
            _Text,
            fr.Derived(inner=fr.Reader(_Text, fr.Xml(root="Root", record="Rec")), transform=lambda frame, _: frame),
        ),
    ],
    ids=["Xml", "XmlRecords", "Sdmx", "Html", "HtmlRecords", "Sheet", "Pdf", "Derived"],
)
def test_a_format_that_decodes_its_own_bytes_takes_no_transcoded_source(
    row: type[msgspec.Struct],
    format: fx.Parser,  # noqa: A002 (the stage's name)
) -> None:
    reads = (
        "reads a message's own bytes, as UTF-8, and refuses one declared in another encoding: it takes no Transcoded"
        " source"
        if isinstance(format, fr.Sdmx)
        else "decodes its own bytes, in the encoding its file declares: it takes no Transcoded source, which hands it"
        " UTF-8"
    )
    with pytest.raises(LayoutError, match=_exactly(f"{type(format).__name__} {reads}")):
        fr.Reader(row, format, source=fr.Transcoded(["cp1252"]))


def test_a_derived_format_over_a_reader_of_text_takes_a_transcoded_source() -> None:
    derived = fr.Derived(inner=fr.Reader(_Text, fr.Csv()), transform=lambda frame, _: frame.rename({"name": "Name"}))
    reader = fr.Reader(_Text, derived, source=fr.Transcoded(["cp1252"]))
    assert reader.rows("Name\nCaf\u00e9\n".encode("cp1252")) == [_Text("Caf\u00e9")]


def test_a_meta_key_no_read_checks_is_refused_when_built_and_one_that_documents_a_field_is_not() -> None:
    zoned = Annotated[dt.datetime, Label("x"), Format("%Y-%m-%d %H:%M", time_zone="UTC"), msgspec.Meta(tz=True)]
    message = (
        "the field 'x''s Meta sets tz, which no read checks: a read checks ge, gt, le, lt, multiple_of, min_length,"
        " max_length and pattern, searched as msgspec searches it"
    )
    with pytest.raises(LayoutError, match=_exactly(message)):
        _built(zoned)
    documented = msgspec.Meta(
        pattern="^[A-Z]+$", title="Code", description="a code", examples=["AB"], extra_json_schema={}, extra={}
    )
    assert _built(Annotated[str, Label("x"), documented]).frame(b"x\nAB\n")["x"].to_list() == ["AB"]


class _Wide(msgspec.Struct, frozen=True, gc=False):
    day: Annotated[str, Label("Day")]
    key: str
    value: int


class _Reported(msgspec.Struct, frozen=True, gc=False):
    name: str
    key: str
    value: int


_REPORTED = fr.Report(line=re.compile(r"(?P<name>\S+) (?P<value>.*)"), framing=[re.compile(r"KEYS (?P<key>.*)")])


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: fr.Reader(_Wide, fr.Csv(), shape=fr.Long(keys=re.compile("[A-Z]"), beside=["nope"])),
            "beside names ['nope'], which are no record fields of the long row",
        ),
        (
            lambda: fr.Reader(_Wide, fr.Csv(), shape=fr.Long(keys=re.compile("[A-Z]"), key_count=2)),
            "the key fields ['day', 'key'] are named by no group of '[A-Z]', and no heading repeats",
        ),
        (
            lambda: fr.Reader(_Reported, fr.Text(), table=_REPORTED, shape=fr.Keyed(key="nope")),
            "the key field 'nope' is no field of the row read from its cells",
        ),
        (
            lambda: fr.Reader(_Reported, fr.Text(), table=_REPORTED, shape=fr.Keyed(key="value")),
            "a keyed report's row has a key field and a value field after it",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Found(key="nope")),
            "the key 'nope' is no field read from a column",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Found(key="name", section="S:", section_field="nope")),
            "the section field 'nope' is no field of the row read from its cells",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Headerless(fields=["name", "nope"])),
            "the fields ['nope'] are no fields of the row read from its cells",
        ),
        (
            lambda: fr.Reader(_Found, fr.Text(), table=fr.Report(line=re.compile(r"(?P<name>\S+) (?P<nope>\d+)"))),
            "the report's groups ['nope'] name no field of the row read from its cells",
        ),
        (
            lambda: fr.Reader(
                _Found,
                fr.Text(),
                table=fr.Report(line=re.compile(r"(?P<name>\S+)"), framing=[re.compile(r"(?P<name>)")]),
            ),
            "the fields ['name'] are both a row's cells and stated by its framing",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Noted(ends="undated")),
            "a table of dated rows is a sheet's, whose cells say which are dates",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Beside()),
            "a table beside others is a sheet's, whose columns stand apart",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Given({"name": "x"}, table=fr.Found(key="name"))),
            "the key 'name' is no field read from a column",
        ),
        (
            lambda: fr.Reader(_Found, fr.Csv(), table=fr.Sectioned(re.compile("Name"), table=fr.Found(key="nope"))),
            "the key 'nope' is no field read from a column",
        ),
        (
            lambda: fr.Reader(_Found, fr.Sheet(), table=fr.Beside(table=fr.Found(key="nope"))),
            "the key 'nope' is no field read from a column",
        ),
    ],
    ids=[
        "a long table's beside",
        "a long table's unnamed keys",
        "a keyed report's key",
        "a keyed report's last field",
        "a found table's key",
        "a found table's section",
        "a headerless file's fields",
        "a report's group",
        "a report's field twice",
        "dated rows of a csv",
        "a csv's table beside others",
        "a given value as a found table's key",
        "a section's found table",
        "a found table beside others",
    ],
)
def test_a_declaration_its_struct_or_format_cannot_read_is_refused_when_built_not_read(
    build: Callable[[], object], message: str
) -> None:
    with pytest.raises(LayoutError, match=_exactly(message)):
        build()


def test_a_heading_and_the_pattern_its_text_fullmatches_go_together() -> None:
    message = (
        "a heading and the pattern its text fullmatches go together: set both heading and heading_pattern, or neither"
    )
    with pytest.raises(LayoutError, match=_exactly(message)):
        fr.HtmlRecords(record="div.r", heading="h4")
    with pytest.raises(LayoutError, match=_exactly(message)):
        fr.HtmlRecords(record="div.r", heading_pattern=re.compile(r"(?P<year>\d{4}) meetings"))


class _Filed(msgspec.Struct, frozen=True, gc=False):
    file: Annotated[str, Label("File"), fr.Link()]


@pytest.mark.parametrize(
    "format", [fr.Csv(), fr.Sheet(), fr.XmlRecords(root="r", record="e")], ids=["Csv", "Sheet", "XmlRecords"]
)
def test_a_link_field_under_a_format_that_reads_no_link_is_refused_when_built(
    format: fx.Parser,  # noqa: A002 (the stage's name)
) -> None:
    message = "the fields ['file'] read a cell's Link, which only an HTML reader (Html, HtmlRecords) reads"
    with pytest.raises(LayoutError, match=_exactly(message)):
        fr.Reader(_Filed, format)


def test_a_csv_that_quotes_nothing_takes_no_misquoted() -> None:
    message = "a Csv that quotes nothing (quote=None) misquotes no cell: misquoted takes a quote"
    with pytest.raises(LayoutError, match=_exactly(message)):
        fr.Csv(quote=None, misquoted=True)


def test_as_written_reads_a_number_field_s_cells_as_written_too() -> None:
    """A number's cell marked AsWritten is typed as the file writes it: no word for none, no cleaner, is applied."""

    class Counted(msgspec.Struct, frozen=True, gc=False):
        count: Annotated[int | None, Label("Count"), AsWritten()]

    assert fr.Reader(Counted, fr.Csv(), null_values=["NA"]).rows(b"Count\n5\n") == [Counted(5)]
    with pytest.raises(ReadError, match=r"^the 'Count' cell 'NA' is not a whole number: row 2$"):
        fr.Reader(Counted, fr.Csv(), null_values=["NA"]).rows(b"Count\nNA\n")
    with pytest.raises(ReadError, match=r"^the 'Count' cell ' 5 ' is not a whole number: row 2$"):
        fr.Reader(Counted, fr.Csv(), cells=[fr.Padded()]).rows(b"Count\n 5 \n")


class _Noted(msgspec.Struct, frozen=True, gc=False):
    key: Annotated[str, Label("k")]
    note: Annotated[str | None, Label("n"), AsWritten()]


_NOTES = [["k", "n"], ["a", "   "], ["b", "NA"], ["c", "x"]]


@pytest.mark.parametrize(
    ("format", "table", "body"),
    [
        (fr.Csv(), fr.Header(), b"k,n\na,   \nb,NA\nc,x\n"),
        (fr.Csv(), fr.Cut(), b"k,n\na,   \nb,NA\nc,x\n"),
        (fr.Csv(), fr.Found(key="key"), b"k,n\na,   \nb,NA\nc,x\n"),
        (fr.Sheet(), fr.Header(), workbook({"S": _NOTES})),
        (fr.Sheet(), fr.Cut(), workbook({"S": _NOTES})),
    ],
    ids=["Csv, Header", "Csv, Cut", "Csv, Found", "Sheet, Header", "Sheet, Cut"],
)
def test_as_written_keeps_a_cell_of_spaces_and_a_word_for_none_under_every_finder(
    format: fx.Parser,  # noqa: A002 (the stage's name)
    table: fx.TableFinder,
    body: bytes,
) -> None:
    """No cell of an ``AsWritten()`` field is blanked or trimmed: the engine blanks the others', not the grid or Cut."""
    reader = fr.Reader(_Noted, format, table=table, null_values=["NA"])
    assert reader.rows(body) == [_Noted("a", "   "), _Noted("b", "NA"), _Noted("c", "x")]


def test_a_long_shape_shows_its_default_key_text_by_name_and_equals_itself_after_pickling() -> None:
    long = fr.Long(re.compile("Y[0-9]{2}"))
    assert "key_text=<method 'group' of 're.Match' objects>" in repr(long)
    assert pickle.loads(pickle.dumps(long)) == long  # noqa: S301 (a stage of its own)
    assert long.key_text(typing.cast("re.Match[str]", re.fullmatch("Y[0-9]{2}", "Y26"))) == "Y26"


@pytest.mark.parametrize(
    ("build", "given"),
    [
        (lambda given: fr.Headers(lacking=[(), given]), ["volume"]),
        (lambda given: fr.Headers(unread=given, blank=given), ["Filler"]),
        (lambda given: fr.Named(required=given, unread=given, blank=given), ["volume"]),
        (fr.Titled, [re.compile("Daily")]),
        (lambda given: fr.Report(line=re.compile("x"), header_lines=given, framing=given), [re.compile("y")]),
        (lambda given: fr.Long(keys=re.compile("[A-Z]"), beside=given), ["day"]),
        (lambda given: fr.Observations(statuses=given, absent=given), ["A"]),
        (fr.Transcoded, ["cp1252"]),
        (lambda given: fr.Headerless(fields=given), ["name"]),
        (lambda given: fr.Beside(at=given), [0]),
        (lambda given: fr.Cut(band=given), [0, None]),
    ],
    ids=["lacking", "unread", "named", "titles", "lines", "beside", "statuses", "encodings", "fields", "at", "band"],
)
def test_a_stage_holds_its_own_copy_of_a_collection_it_is_built_with(
    build: Callable[[list[typing.Any]], object], given: list[object]
) -> None:
    built, held = build(given), build(list(given))
    shown = repr(built)
    given.append(given[0])
    assert built == held
    assert repr(built) == shown
    assert hash(built) == hash(held)


def test_a_set_given_for_a_collection_is_held_as_a_frozenset() -> None:
    assert type(fr.Named(unread={"Filler"}).unread) is frozenset


@pytest.mark.parametrize(
    ("build", "setting"),
    [
        (fr.Given, "values"),
        (lambda given: fr.Xml(root="x:r", record="e", namespaces=given), "namespaces"),
        (lambda given: fr.XmlRecords(root="x:r", record="e", namespaces=given), "namespaces"),
        (lambda given: dataclasses.replace(_SDMX, series="x:Series", namespaces=given), "namespaces"),
    ],
    ids=["given values", "an xml table's namespaces", "xml records' namespaces", "an sdmx message's namespaces"],
)
def test_a_stage_holds_a_read_only_copy_of_a_mapping_shown_as_a_dict_and_hashed_by_its_items(
    build: Callable[[dict[str, str]], object], setting: str
) -> None:
    given = {"x": "urn:x"}
    stage = build(given)
    held = getattr(stage, setting)
    given["x"] = "urn:y"
    assert held == {"x": "urn:x"}
    assert len(held) == 1
    with pytest.raises(TypeError):
        typing.cast("dict[str, str]", held)["x"] = "urn:y"
    assert f"{setting}={{'x': 'urn:x'}}" in repr(stage)  # a dict's repr, not mappingproxy({...})
    assert hash(stage) == hash(build({"x": "urn:x"}))


# --- A stage of one's own: the grids and tables flatread.extend hands it and takes back, and the parts it reads -------


@dataclasses.dataclass(frozen=True)
class _Capitals:
    """A finder of one's own: a sheet's table below row 1, a header writing the struct's labels in capitals."""

    renamed: bool
    stated: frozenset[str] = frozenset()
    vouches: bool = False

    def find(self, grid: fx.Grid, read: fx.ReadContext) -> fx.Table:
        cells = typing.cast("fx.Cells", grid)
        labels = {column.label.upper(): column.label for column in read.columns.values()}
        names = {str(at): labels[text] for at, text in enumerate(cells.text.row(0))}
        rows = cells.slice(1)
        table = fx.Table(rows.text, rows.numbers, rows.kinds, rows.floats, rows.moments)
        return table.renamed(names) if self.renamed else dataclasses.replace(table, cells=table.cells.rename(names))


def test_a_stage_of_one_s_own_renames_a_sheet_s_table_in_every_frame_or_is_refused() -> None:
    body = workbook({"S": [["SYMBOL", "VOLUME"], ["A", 7]]})
    assert fr.Reader(_Volume, fr.Sheet(), table=_Capitals(renamed=True)).rows(body) == [_Volume("A", 7)]
    with pytest.raises(
        LayoutError,
        match=r"^the table's kinds are columns \['0', '1'\], where its cells are \['Symbol', 'Volume'\]: a stage "
        r"renames or selects a table's columns in every frame, by its renamed\(\) or selected\(\)$",
    ):  # until 2026-11-29 the engine's polars.ColumnNotFoundError: "Symbol" not found
        fr.Reader(_Volume, fr.Sheet(), table=_Capitals(renamed=False)).rows(body)


def test_a_table_is_renamed_and_its_columns_picked_in_every_frame() -> None:
    kinds = pl.DataFrame({"a": ["number"], "b": ["text"]})
    floats = pl.DataFrame({"a": [1.0], "b": [None]}, schema={"a": pl.Float64, "b": pl.Float64})
    table = fx.Table(pl.DataFrame({"a": ["1"], "b": ["x"]}), pl.Series([2]), kinds, floats, None, frozenset({"b"}))
    renamed = table.renamed({"b": "B"})
    assert [None if f is None else f.columns for f in renamed.frames()] == [["a", "B"], ["a", "B"], ["a", "B"], None]
    assert renamed.written == {"B"}
    selected = table.selected(["b"])
    assert [None if f is None else f.columns for f in selected.frames()] == [["b"], ["b"], ["b"], None]
    assert (selected.written, table.selected(["a"]).written) == ({"b"}, frozenset())
    assert selected.numbers.to_list() == [2]


@pytest.mark.parametrize(
    ("frames", "numbers", "message"),
    [
        (
            {"kinds": pl.DataFrame({"b": ["text"]})},
            [2],
            r"^the table's kinds are columns \['b'\], where its cells are \['a'\]: ",
        ),
        (
            {"moments": pl.DataFrame({"a": [None, None]})},
            [2],
            r"^the table's moments are 2 rows, where its cells are 1 row$",
        ),
        ({}, [2, 3], r"^the table's numbers are 2, where its cells are 1 row$"),
    ],
    ids=["another frame's columns", "another frame's height", "numbers of another count"],
)
def test_a_table_whose_frames_disagree_is_refused(
    frames: dict[str, typing.Any], numbers: list[int], message: str
) -> None:
    with pytest.raises(LayoutError, match=message):
        fx.Table(pl.DataFrame({"a": ["1"]}), pl.Series(numbers), **frames)
    assert fx.Table(pl.DataFrame(), pl.Series([2, 3])).cells.height == 0  # polars holds no rows in no columns


@dataclasses.dataclass(frozen=True)
class _Days:
    """A source of one's own read part by part, its parts the bodies *parts* holds, each named by its day."""

    parts: tuple[bytes, ...]
    every: bool = True
    stated: frozenset[str] = frozenset()

    def open(self, body: bytes, read: fx.ReadContext) -> contextlib.AbstractContextManager[fx.Stream]:
        del read
        return contextlib.nullcontext(io.BytesIO(body))  # never called: the reader opens each part

    def each(self, body: bytes) -> list[tuple[re.Match[str], contextlib.AbstractContextManager[fx.Stream]]]:
        del body
        named = re.compile(r"day \d")
        return [
            (typing.cast("re.Match[str]", named.fullmatch(f"day {n}")), contextlib.nullcontext(io.BytesIO(part)))
            for n, part in enumerate(self.parts)
        ]


@dataclasses.dataclass(frozen=True)
class _NoSheets:
    """A format of one's own read part by part, a file of no parts."""

    every: bool = True
    stated: frozenset[str] = frozenset()

    def grid(self, stream: fx.Stream, read: fx.ReadContext) -> fx.Grid:
        return fr.Csv().grid(stream, read)  # never called: the file has no part

    def each(self, data: bytes) -> tuple[()]:
        del data
        return ()


def test_a_stage_s_parts_are_any_iterable_closed_if_it_can_be() -> None:
    # Until 2026-11-29 the reader closed every stage's parts: a list raised AttributeError
    reader = fr.Reader(_Volume, fr.Csv(), source=_Days((b"Symbol,Volume\nA,1\n", b"Symbol,Volume\nB,2\n")))
    assert reader.rows(b"") == [_Volume("A", 1), _Volume("B", 2)]


@pytest.mark.parametrize(
    ("stages", "what"),
    [({"source": _Days(())}, "source"), ({"format": _NoSheets()}, "format")],
    ids=["a source", "a format"],
)
def test_a_body_of_no_parts_is_empty_or_no_rows_where_the_reader_takes_none(
    stages: dict[str, typing.Any], what: str
) -> None:
    built: dict[str, typing.Any] = {"format": fr.Csv(), **stages}
    with pytest.raises(EmptyBodyError, match=rf"^the {what} found no part in the body$"):
        fr.Reader(_Volume, **built).frame(b"")
    frame = fr.Reader(_Volume, **built, empty=True).frame(b"")  # until 2026-11-29 polars' ValueError, of no frames
    assert frame.equals(fr.Reader(_Volume, fr.Csv(), empty=True).frame(b"Symbol,Volume\n"))


@pytest.mark.parametrize(
    ("start", "end"), [(-2, -1), (-3, None), (1, -1), (-10, 2), (4, 2), (2, 10), (10, None), (-1, None), (0, -10)]
)
def test_a_grid_s_slice_is_python_s(start: int, end: int | None) -> None:
    rows = list("abcde")
    numbers = pl.Series(range(1, 6))
    lines = fx.Lines(cells=pl.DataFrame({"0": rows}), widths=pl.Series([1] * 5), raw=pl.Series(rows), numbers=numbers)
    cells = fx.Cells(pl.DataFrame({"0": rows}), pl.Series(rows), numbers, kinds=pl.DataFrame({"0": ["text"] * 5}))
    # until 2026-11-29 a negative start was taken as it was given: slice(-2, -1) read the last two rows
    assert lines.slice(start, end).raw.to_list() == rows[start:end]
    sliced = cells.slice(start, end)
    assert sliced.raw.to_list() == sliced.text["0"].to_list() == rows[start:end]
    assert sliced.numbers.to_list() == list(range(1, 6))[start:end]
    assert typing.cast("pl.DataFrame", sliced.kinds).height == len(rows[start:end])


class _Pairs:
    """A format of one's own that knows its labels: each line a record of ``label=value`` cells, split at ``|``."""

    def grid(self, stream: fx.Stream, read: fx.ReadContext) -> fx.Cells:
        labels = [column.label for column in read.columns.values()]
        records = [dict(cell.split("=") for cell in line.split("|")) for line in stream.read().decode().splitlines()]
        return fx.records_of(pl.DataFrame(records, schema=dict.fromkeys(labels, pl.String)))


def test_a_format_of_one_s_own_that_knows_its_labels_returns_records_of_its_text() -> None:
    rows = fr.Reader(_Volume, _Pairs()).rows(b"Volume=7|Symbol=A\nSymbol=B|Volume=2\n")
    assert rows == [_Volume("A", 7), _Volume("B", 2)]
