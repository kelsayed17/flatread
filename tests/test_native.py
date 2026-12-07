"""The native core held to its oracles: each kernel against what flatread read with before it, on generated input.

``split_csv`` against ``_reference``, how flatread split delimited text before the native core: ``csv.reader`` over
the body's lines split at LF, a lone CR read as a cell's text through a stand-in character. The bodies are dense in what
a tokenizer can get wrong (separators, quotes, CR, LF, a multi-byte separator), and the two must agree on every cell,
width, raw line and line number, or refuse the same body with the same words at the same row; a file whose lines close
with a separator, against ``_closed_reference``, ``csv``'s rows closed. ``_lines``, polars' split of a body holding no
NUL and the native split, with no separator, of one that holds one, against ``_by_lines``, how polars split a text
file's lines before.

``type_plain`` against ``_polars_typed``, the engine's polars expressions before it: each column of text cells typed
as a plain field, the same values, or refused alike.

``split_fixed`` against ``_polars_cut``, the polars expressions ``Fixed``'s grid cut its lines by before it: lines
dense in spaces and in characters of one to four bytes, cut at generated spans, each cell and width alike.

``read_moments`` against ``flatread._columns._polars_moments``, how ``_moment`` read dates and times in polars before
it: generated formats of every directive the core reads (and periods, alternatives, a period's end), cells written in
them beside cells near them, blank ones and words for no value, each value and each refusal alike.

``Workbook`` against what a sheet holds: each cell's kind, text and value in one read, and the cells it refuses. Its
oracle, the grid fastexcel's loads made before it, is the sheet tests' (``tests/test_hardening_sheets.py``): their
outcomes are that grid's.

``check_xls`` against ``tests.support.xls_bound``, the Python reading of an ``.xls``'s bound it ports: generated BIFF8
workbook streams, dense in what a bound can read wrong (cells far apart, MULRK runs that wrap, STRING records before
and after their FORMULA, DIMENSIONS records of every size and of rows that wrap, sheets placed in one another, in the
globals and past the stream, records cut short), each in a compound document of the builder's, its words tampered
with, under small caps: each refused alike, by the same words, or each passed.

``read_sdmx`` against ``tests.support.iterparse.Iterparsed``, ``Sdmx``'s grid as lxml's ``iterparse`` read it before
it: generated SDMX-ML messages, read by observation and by series, bare and as a zip's member, dense in what a reader
can read wrong (namespaces bound, rebound and missing, attributes absent, present and of no field, annotations right
and wrong, an observation outside its series, a key twice, text, comments and elements where a series should be, a
message cut short or past its bound outside its series), each frame alike or each refused alike. A message neither
well-formed is refused in each one's own words (libxml2's, the core's), and a cut one by each as cut, but where libxml2
placed the fault of a cut before the message's end, which the core names as the cut it is.
"""

import contextlib
import csv
import datetime as dt
import io
import math
import os
import re
import struct
import typing
import zipfile
from typing import Annotated
from unittest import mock

import msgspec
import polars as pl
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from lxml import etree

import flatread as fr
from flatread import _columns, _excel, _native
from flatread._stages import _raw
from flatread.errors import ReadError, TruncatedFileError, UnknownLayoutError
from flatread.fields import AsWritten, Format
from tests.support import sdmx, xls_bound
from tests.support.compound import compound
from tests.support.iterparse import Iterparsed
from tests.support.workbooks import FIRST_SHEET, swapped
from tests.support.xlsx import workbook
from tests.support.zips import zipped

if typing.TYPE_CHECKING:
    from collections.abc import Sequence

    from flatread import extend as fx

_LONE_CR = re.compile(r"\r(?!\n)")


def _split_by_csv(
    text: str, separator: str, quote: str | None, *, strict: bool
) -> tuple[list[list[str | None]], list[str], list[int], tuple[str, int, str] | None]:
    """Split *text* as flatread 0.5.0's ``Csv._whole(parse=False)`` did: each row's cells, raw text and first line.

    And ``csv``'s refusal after them, or ``None``: its words, the refused row's first line, and why (``cut`` or
    ``misquoted``).
    """
    lone = _LONE_CR.search(text) is not None
    stand_in = next(chr(c) for c in range(0xE000, 0xF900) if chr(c) not in text) if lone else ""
    split = (_LONE_CR.sub(stand_in, text) if lone else text).split("\n")
    lines = [line + "\n" for line in split[:-1]] + ([split[-1]] if split[-1] else [])
    quoting = csv.QUOTE_NONE if quote is None else csv.QUOTE_MINIMAL
    reader = csv.reader(lines, delimiter=separator, quotechar=quote or '"', quoting=quoting, strict=strict)
    rows: list[list[str | None]] = []
    ends: list[int] = []
    refusal = None
    try:
        for cells in reader:
            ends.append(reader.line_num)
            rows.append([(cell.replace(stand_in, "\r") if lone else cell) or None for cell in cells] or [None])
    except csv.Error as e:
        why = "cut" if "unexpected end of data" in str(e) else "misquoted"
        refusal = (str(e), ends[-1] + 1 if ends else 1, why)
    starts = [1, *(end + 1 for end in ends)][: len(ends)]
    raw = ["".join(lines[start - 1 : end]).rstrip("\r\n") for start, end in zip(starts, ends, strict=True)]
    if lone:
        raw = [line.replace(stand_in, "\r") for line in raw]
    return rows, raw, starts, refusal


def _reference(text: str, separator: str, quote: str | None, *, strict: bool) -> tuple[object, ...]:
    """Split *text* as :func:`_split_by_csv` does: cells, widths, raw text, line numbers; or ``csv``'s refusal."""
    rows, raw, starts, refusal = _split_by_csv(text, separator, quote, strict=strict)
    if refusal is not None:
        return refusal
    return rows, [len(row) for row in rows], raw, starts


def _closed_reference(
    text: str, separator: str, quote: str | None, *, strict: bool, closing: str
) -> tuple[object, ...]:
    """Split *text* as :func:`_reference` does, each row's line closed by its separator as *closing* says.

    Where a row's line ends with the separator, past an empty last cell, that cell is no cell. Under ``"always"``
    the first row whose line does not, or that a quoted cell spans lines of, is refused at its first line, unless
    ``csv`` refuses a row before it.
    """
    rows, raw, starts, refusal = _split_by_csv(text, separator, quote, strict=strict)
    closed: list[list[str | None]] = []
    for row, line, start in zip(rows, raw, starts, strict=True):
        closes = len(row) > 1 and row[-1] is None and line.endswith(separator)
        if closing == "always" and (not closes or "\n" in line):
            return "does not end with its closing separator", start, "unclosed"
        closed.append(row[:-1] if closes else row)
    if refusal is not None:
        return refusal
    return closed, [len(row) for row in closed], raw, starts


def _native_split(
    text: str, separator: str, quote: str | None, *, strict: bool, closing: str | None = None, piece: int | None = None
) -> tuple[object, ...]:
    try:
        table = pl.DataFrame(_native.split_csv(text.encode(), separator, quote, strict, closing, piece=piece))
    except _native.SplitError as e:
        message, row, why = e.args
        return message, row, why
    widths = table["width"].to_list()
    cells = table.drop("width", "raw", "number")
    rows = [list(row[:width]) for row, width in zip(cells.iter_rows(), widths, strict=True)]
    return rows, widths, table["raw"].to_list(), table["number"].to_list()


_DIALECTS = st.sampled_from([(",", '"'), ("|", '"'), ("\t", None), ("¦", "'"), (",", None), (";", "«")])


@st.composite
def _bodies(draw: st.DrawFn) -> tuple[str, str, str | None]:
    separator, quote = draw(_DIALECTS)
    pieces = ["a", "bc", "1", " ", separator, "\n", "\r\n", "\r", "é", "\x00", "\x0c", '"', quote or '"']
    return "".join(draw(st.lists(st.sampled_from(pieces), min_size=1, max_size=40))), separator, quote


_SETTINGS = settings(max_examples=3000, derandomize=True, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@_SETTINGS
@given(_bodies(), st.booleans())
@example(body=('a,"b""c",d\n"x\ny",2\r\n\n', ",", '"'), strict=True)
@example(body=('"ts." Holdings o"\nx', ",", '"'), strict=False)
@example(body=('a,"open\nb', ",", '"'), strict=False)
@example(body=("lone\rcr\r\r\n", ",", '"'), strict=True)
@example(body=('a,"b"c\n', ",", '"'), strict=True)
def test_split_csv_reads_as_csv_reads(body: tuple[str, str, str | None], strict: bool) -> None:  # noqa: FBT001
    text, separator, quote = body
    assert _native_split(text, separator, quote, strict=strict) == _reference(text, separator, quote, strict=strict)


@_SETTINGS
@given(_bodies(), st.booleans(), st.sampled_from(["always", "sometimes"]))
@example(body=('A,B\n1,"x,\ny"\n2,z,\n', ",", '"'), strict=True, closing="sometimes")
@example(body=('A,B,\n1,"x,\ny",\n', ",", '"'), strict=True, closing="always")
@example(body=('A,B,\n1,"x",\r\n,\n\n', ",", '"'), strict=True, closing="always")
@example(body=('A|B|\nx|"y"z|\n', "|", '"'), strict=True, closing="always")
@example(body=('a,"b\nc"d,\n', ",", '"'), strict=False, closing="always")
def test_split_csv_closes_each_row_as_its_line_closes(
    body: tuple[str, str, str | None],
    strict: bool,  # noqa: FBT001
    closing: str,
) -> None:
    text, separator, quote = body
    native = _native_split(text, separator, quote, strict=strict, closing=closing)
    assert native == _closed_reference(text, separator, quote, strict=strict, closing=closing)


def _split_frame(
    body: bytes, separator: str, quote: str | None, *, strict: bool, closing: str | None, piece: int | None = None
) -> pl.DataFrame | tuple[object, ...]:
    """Return the frame `split_csv` splits *body* into, cut in pieces of *piece* bytes, or the args of its refusal."""
    try:
        return pl.DataFrame(_native.split_csv(body, separator, quote, strict, closing, piece=piece))
    except _native.SplitError as e:
        return e.args


def _same_split(cut: pl.DataFrame | tuple[object, ...], whole: pl.DataFrame | tuple[object, ...]) -> bool:
    """Whether two splits are one: the same columns of the same cells, or the same refusal."""
    if isinstance(cut, tuple) and isinstance(whole, tuple):
        return cut == whole
    frames = isinstance(cut, pl.DataFrame) and isinstance(whole, pl.DataFrame)
    return frames and cut.schema == whole.schema and cut.equals(whole)


@_SETTINGS
@given(_bodies(), st.booleans(), st.sampled_from([None, "always", "sometimes"]), st.integers(1, 16))
@example(body=('a"b,"c\nd"\nx,y\n', ",", '"'), strict=True, closing=None, piece=1)
@example(body=('a,"b\n\n\nc"\nd\n', ",", '"'), strict=False, closing=None, piece=1)
@example(body=('x,"\n"\n"\n",y\n', ",", '"'), strict=True, closing=None, piece=1)
@example(body=('A,\n"x\ny",\nz\n', ",", '"'), strict=True, closing="always", piece=1)
@example(body=('a\n"b\nc\n', ",", '"'), strict=True, closing=None, piece=1)
def test_split_csv_in_pieces_splits_as_split_whole(
    body: tuple[str, str, str | None],
    strict: bool,  # noqa: FBT001
    closing: str | None,
    piece: int,
) -> None:
    """Cut in pieces of *piece* bytes or more, each after a LF (every line its own piece for 1), a body splits as it
    does whole, and as ``csv`` reads it: the same rows numbered by the same lines, of as many columns, or the same
    refusal. A cut inside a quoted cell (``a"b,"c`` LF ``d"``, its LF quoted after two quotes) is split again on.
    """
    text, separator, quote = body
    whole = _split_frame(text.encode(), separator, quote, strict=strict, closing=closing)
    assert _same_split(
        _split_frame(text.encode(), separator, quote, strict=strict, closing=closing, piece=piece), whole
    )
    if closing is None:
        reference = _reference(text, separator, quote, strict=strict)
    else:
        reference = _closed_reference(text, separator, quote, strict=strict, closing=closing)
    assert _native_split(text, separator, quote, strict=strict, closing=closing, piece=piece) == reference


def _row(row: int) -> bytes:
    """Return a row of a kind a cut may fall in: a quoted cell over lines, a doubled quote, a quote in an unquoted cell,
    a CRLF, a lone CR, a blank line.
    """
    kinds = [
        b"%d,plain,1.5\n",
        b'%d,"two\nlines",2\n',
        b'%d,"a ""quoted"" word",3\r\n',
        b"%d,5'10\",4\n",
        b'%d,"\n\n\n",5\n',
        b"%d,lone\rcr,6\n",
    ]
    return b"\n" if row % 97 == 0 else kinds[row % len(kinds)] % row


_ROWS = b"n,text,value\n" + b"".join(map(_row, range(1, 80_000)))


@pytest.mark.parametrize(
    ("body", "strict", "closing"),
    [
        (_ROWS, True, None),
        (_ROWS, False, None),
        (_ROWS[:1_000_000] + b'x,"y"z\n' + _ROWS[1_000_000:], True, None),
        (_ROWS + b'"left open\n', True, None),
        (b"a,b,\n" * 200_000 + b"a,b\n" + b"a,b,\n" * 100_000, True, "always"),
        (b"a\n" * 600_000 + b"," * 300_000 + b"\n", True, None),
    ],
    ids=["rows", "loose", "misquoted", "cut", "unclosed", "too wide"],
)
def test_split_csv_splits_a_body_of_a_mib_or_more_a_piece_a_core_as_split_whole(
    body: bytes,
    strict: bool,  # noqa: FBT001
    closing: str | None,
) -> None:
    """A body of 1 MiB or more is split in a piece a core, on threads, each a batch: as split whole, its refusal too.

    Its rows are of every kind a cut may fall in, two in five of its line breaks inside quoted cells. A refusal is the
    first piece's to refuse from a row's start, numbered by its line in the body; a grid past its bound is refused by
    the body split whole.
    """
    whole = _split_frame(body, ",", '"', strict=strict, closing=closing, piece=len(body))
    cut = _split_frame(body, ",", '"', strict=strict, closing=closing)
    assert _same_split(cut, whole)
    if isinstance(cut, pl.DataFrame) and (os.process_cpu_count() or 1) > 1:
        assert cut.n_chunks() > 1


def test_split_csv_refuses_a_piece_of_no_bytes() -> None:
    with pytest.raises(ValueError, match=r"^a piece holds a byte or more$"):
        _native.split_csv(b"a", ",", '"', True, piece=0)  # noqa: FBT003


def test_split_csv_refuses_a_separator_of_two_characters() -> None:
    with pytest.raises(ValueError, match="one character"):
        _native.split_csv(b"a", ",,", '"', True)  # noqa: FBT003


def test_split_csv_refuses_a_closing_of_another_word() -> None:
    with pytest.raises(ValueError, match=r"^a closing separator is always or sometimes, not never$"):
        _native.split_csv(b"a", ",", '"', True, "never")  # noqa: FBT003


def test_split_csv_refuses_a_body_not_utf8() -> None:
    with pytest.raises(UnicodeDecodeError, match="can't decode byte 0xff in position 0"):
        _native.split_csv(b"\xff", ",", '"', True)  # noqa: FBT003


def test_the_bound_s_figures_are_the_native_core_s() -> None:
    """The bound a body is split to, which ``Cut`` and ``Noted`` hold their grids to beside the splitter, reads its
    figures here.
    """
    figures = (_native.CELLS_A_BYTE, _native.FEWEST_CELLS, _native.COLUMN_CELLS)
    charges = (_native.CUT_COLUMN_CELLS, _native.NOTED_COLUMN_CELLS, _native.SHEET_COLUMN_CELLS)
    text = (_native.TEXT_A_BYTE, _native.FEWEST_TEXT)
    assert (*figures, *charges, *text) == (4, 1 << 20, 512, 1408, 1280, 704, 256, 1 << 24)


def _padded(rows: int, width: int) -> bytes:
    """Return a header, a row of *width* empty cells and short rows, *rows* in all: a grid its rows pad to *width*."""
    return b"a\n" + b"," * (width - 1) + b"\n" + b"x\n" * (rows - 2)


@pytest.mark.parametrize(
    ("body", "past", "row"),
    [
        # Under 256 KiB, 2^20 cells: 512 rows and 512 for the columns, by 1024; a row more, or a column.
        (_padded(512, 1024), [_padded(513, 1024), _padded(512, 1025)], 2),
        # 4 a byte past it: (200,000 + 512) x 7 cells, under 4 x 400,005 bytes; a column more passes 4 x 400,006.
        (_padded(200_000, 7), [_padded(200_000, 8)], 2),
        # A row of commas alone, a cell a byte: (1 + 512) x 2,044 cells, under 2^20; a column more passes it.
        (b"," * 2_043 + b"\n", [b"," * 2_044 + b"\n"], 1),
    ],
    ids=["ragged", "4 a byte", "one wide row"],
)
def test_split_csv_splits_a_grid_to_its_bound_and_refuses_the_row_widening_it_past(
    body: bytes, past: list[bytes], row: int
) -> None:
    """The grid, its rows padded to the widest and each column 512 cells more (what a read spends on a column), holds
    at most 4 cells a byte of the body, and 2^20 for one under 256 KiB. The widest row is refused once the grid would
    pass them, before it pads.
    """
    rows, width = body.count(b"\n"), body.split(b"\n")[row - 1].count(b",") + 1
    frame = pl.DataFrame(_native.split_csv(body, ",", '"', True))  # noqa: FBT003
    assert (frame.height, frame.width - 3) == (rows, width)
    assert (rows + 512) * width <= max(1 << 20, 4 * len(body))
    for wider in past:
        with pytest.raises(_native.SplitError) as raised:
            _native.split_csv(wider, ",", '"', True)  # noqa: FBT003
        cells = max(1 << 20, 4 * len(wider))
        assert raised.value.args == (
            f"widens the grid past the {cells} cells a body of {len(wider)} bytes is split into",
            row,
            "wide",
        )


def _by_lines(text: str) -> list[str]:
    """Split *text* as flatread 0.5.0's ``_lines`` did, by polars' CSV reader on a NUL, for text holding none.

    At each LF, a byte order mark opening it off, and each line's CR before its LF off, as is a CR closing the text,
    which polars read as its last line's end.
    """
    lines = text.removeprefix("\ufeff").split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


_LINES = st.lists(st.sampled_from(["a", " ", "\n", "\r\n", "\r", "é", "\x00", "\x0c", '"', ",", "\ufeff", "\x85"]))


@_SETTINGS
@given(_LINES.map("".join))
@example(text="\ufeffa\x00b\r\n\x00\n\r")
def test_lines_are_split_as_polars_split_them_a_nul_a_character_of_its_line(text: str) -> None:
    assert _columns._lines(text.encode()).to_list() == _by_lines(text)


def _polars_typed(
    cells: list[str | None], scalar: type, null_values: list[str], *, exact: bool, as_written: bool
) -> list[typing.Any] | None:
    """Type *cells* as flatread 0.5.0's ``Engine._fused`` did, in polars; ``None`` where it refused the column."""
    text = pl.col("cell")
    stripped = text.str.strip_chars()
    blanked = (
        text
        if as_written
        else text.replace(["", *null_values], None)
        if exact and scalar is str
        else pl.when(stripped != "").then(text).replace(["", *null_values], None)
    )
    if scalar is str:
        value = blanked
    elif scalar is bool:
        value = blanked.replace_strict({"true": True, "false": False}, default=None, return_dtype=pl.Boolean)
    else:
        dtype = pl.Int64 if scalar is int else pl.Float64
        value = pl.when(blanked.is_not_null()).then((blanked if exact else stripped).cast(dtype, strict=False))
    typed = pl.DataFrame({"cell": cells}, schema={"cell": pl.String}).select(blanked.alias("b"), value.alias("v"))
    underflowed = scalar is float and typed.filter(pl.col("v") == 0)["b"].str.contains(r"^[^eE]*[1-9]").any()
    if (typed["b"].is_not_null() & typed["v"].is_null()).any() or underflowed:
        return None
    return typed["v"].to_list()


def _native_typed(
    cells: list[str | None], scalar: type, null_values: list[str], *, exact: bool, as_written: bool
) -> list[typing.Any] | None:
    frame = pl.DataFrame({"0": cells}, schema={"0": pl.String})
    stream, refused = _native.type_plain(frame, [("f", scalar.__name__, as_written)], null_values, exact)
    return None if refused else pl.DataFrame(stream)["f"].to_list()


def _same(left: list[typing.Any] | None, right: list[typing.Any] | None) -> bool:
    """Whether two typed columns agree, a NaN equal to a NaN and 0.0 told from -0.0."""
    if left is None or right is None:
        return left is right
    return len(left) == len(right) and all(
        (a == b and (not isinstance(a, float) or math.copysign(1, a) == math.copysign(1, b)))
        or (isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b))
        for a, b in zip(left, right, strict=True)
    )


_PIECES = ["0", "1", "7", "9", "-", "+", ".", "e", "E", "_", " ", "\t", "\u00a0", "\u200b", "\u3000", "inf", "nan",
           "Infinity", "NaN", "true", "false", "True", "x", "ND", "٣", "\uff15", "9223372036854775807",
           "400"]  # fmt: skip
_CELL = st.one_of(st.none(), st.just(""), st.lists(st.sampled_from(_PIECES), min_size=1, max_size=6).map("".join))


@_SETTINGS
@given(
    st.lists(_CELL, max_size=8),
    st.sampled_from([str, int, float, bool]),
    st.sampled_from([[], ["ND"], [".", " "], ["nan"]]),
    st.booleans(),
    st.booleans(),
)
@example(cells=["1e-400"], scalar=float, null_values=[], exact=True, as_written=False)
@example(cells=[" 5", "-0", "+7"], scalar=int, null_values=[], exact=False, as_written=False)
@example(cells=["9223372036854775808"], scalar=int, null_values=[], exact=True, as_written=False)
def test_type_plain_types_as_polars_typed(
    cells: list[str | None],
    scalar: type,
    null_values: list[str],
    exact: bool,  # noqa: FBT001
    as_written: bool,  # noqa: FBT001
) -> None:
    rules = {"exact": exact, "as_written": as_written}
    assert _same(_native_typed(cells, scalar, null_values, **rules), _polars_typed(cells, scalar, null_values, **rules))


def test_type_plain_keeps_a_column_split_into_chunks_and_types_each_chunk() -> None:
    frame = pl.concat([pl.DataFrame({"0": ["1", None]}), pl.DataFrame({"0": ["3"]})], rechunk=False)
    stream, refused = _native.type_plain(frame, [("n", "int", False)], [], True)  # noqa: FBT003
    assert (pl.DataFrame(stream)["n"].to_list(), refused) == ([1, None, 3], [])


def test_type_plain_types_a_frame_whose_columns_are_chunked_apart() -> None:
    # A column of two chunks beside one of one: no batch holds a chunk of each, so the frame is typed rechunked.
    frame = pl.concat([pl.DataFrame({"0": ["1", None]}), pl.DataFrame({"0": ["3"]})], rechunk=False)
    frame = frame.with_columns(pl.Series("1", ["x", "y", "z"]))
    assert frame.n_chunks("all") == [2, 1]
    stream, refused = _native.type_plain(frame, [("n", "int", False), ("t", "str", False)], [], True)  # noqa: FBT003
    assert (pl.DataFrame(stream).rows(), refused) == ([(1, "x"), (None, "y"), (3, "z")], [])


def test_type_plain_types_a_table_past_its_threads_threshold_as_polars_typed() -> None:
    # 60 columns of 1,000 cells: past PARALLEL's 50,000 (rust/lib.rs), and more columns than a machine has cores, so
    # each thread types several, dealt round. Column 31's one bad cell refuses it alone.
    scalars = [str, int, float, bool]
    words = {str: ["a", " ", "", None, "ND"], int: ["1", " 2", "-3", None, ""], float: ["1.5", "nan", "-0", None, "ND"],
             bool: ["true", "false", None, "", " "]}  # fmt: skip
    columns = [[words[scalars[at % 4]][(at + row) % 5] for row in range(1_000)] for at in range(60)]
    columns[31][500] = "x"
    fields = [(f"f{at}", scalars[at % 4].__name__, False) for at in range(60)]
    frame = pl.DataFrame(
        {str(at): cells for at, cells in enumerate(columns)}, schema={str(at): pl.String for at in range(60)}
    )
    stream, refused = _native.type_plain(frame, fields, ["ND"], False)  # noqa: FBT003
    typed = pl.DataFrame(stream)
    assert refused == ["f31"]
    for at, cells in enumerate(columns):
        expected = _polars_typed(cells, scalars[at % 4], ["ND"], exact=False, as_written=False)
        assert (at == 31) is (expected is None)
        if expected is not None:
            assert _same(typed[f"f{at}"].to_list(), expected), at


def test_type_plain_types_a_tall_table_piece_by_piece_as_polars_typed() -> None:
    # 40,000 rows: three pieces of PIECE's 16,384 rows (rust/lib.rs) a column, past PARALLEL's 50,000 cells, each piece
    # of each column typed on its own. Column 1's one bad cell, in its last piece, refuses it alone.
    rows = 40_000
    columns: list[list[str | None]] = [
        [str(row % 97) for row in range(rows)],
        [f"{row / 8}" for row in range(rows)],
        [("a", "", "ND")[row % 3] for row in range(rows)],
    ]
    columns[1][rows - 1] = "x"
    scalars = [int, float, str]
    frame = pl.DataFrame({str(at): cells for at, cells in enumerate(columns)}, schema=dict.fromkeys("012", pl.String))
    fields = [(f"f{at}", scalar.__name__, False) for at, scalar in enumerate(scalars)]
    stream, refused = _native.type_plain(frame, fields, ["ND"], True)  # noqa: FBT003
    typed = pl.DataFrame(stream)
    assert (refused, typed.columns, typed.height) == (["f1"], ["f0", "f2"], rows)
    for at in (0, 2):
        expected = _polars_typed(columns[at], scalars[at], ["ND"], exact=True, as_written=False)
        assert _same(typed[f"f{at}"].to_list(), expected), at


_Cut = tuple[list[tuple[typing.Any, ...]], list[typing.Any]]


def _polars_cut(lines: list[str | None], spans: list[tuple[int, int]]) -> _Cut:
    """Cut *lines* at *spans* as flatread 0.5.0's ``Fixed`` grid did, in polars: the cells by row, and the widths."""
    frame = pl.DataFrame({"line": lines}, schema={"line": pl.String})
    line, ends = pl.col("line"), [0, *(end for _, end in spans)]
    laid = frame.select(
        pl.all_horizontal(
            line.str.len_chars() == spans[-1][1],
            *(
                line.str.slice(end, start - end).str.strip_chars(" ") == ""
                for (start, _), end in zip(spans, ends[:-1], strict=True)
            ),
        )
    ).to_series()
    cells = frame.select(
        pl.when(laid)
        .then(line.str.slice(start, end - start).str.strip_chars(" "))
        .otherwise(pl.lit(None, pl.String))
        .alias(str(at))
        for at, (start, end) in enumerate(spans)
    )
    widths = pl.select(pl.when(laid).then(len(spans)).otherwise(0).cast(pl.Int64)).to_series()
    return cells.rows(), widths.to_list()


def _native_cut(lines: list[str | None], spans: list[tuple[int, int]]) -> _Cut:
    cut = pl.DataFrame(_native.split_fixed(pl.DataFrame({"line": lines}, schema={"line": pl.String}), spans))
    return cut.drop("width").rows(), cut["width"].to_list()


@st.composite
def _spans(draw: st.DrawFn) -> list[tuple[int, int]]:
    """One to four spans, in order and apart: each a gap of 0 to 2 characters after the last, then 1 to 4 of its own."""
    spans: list[tuple[int, int]] = []
    end = 0
    for _ in range(draw(st.integers(1, 4))):
        start = end + draw(st.integers(0, 2))
        end = start + draw(st.integers(1, 4))
        spans.append((start, end))
    return spans


_LINE = st.one_of(st.none(), st.text(st.sampled_from(" a1\té中😀"), max_size=14))


@_SETTINGS
@given(st.lists(_LINE, max_size=6), _spans())
@example(lines=["ab  cd", "ab  c", "ab x d", "é  中😀", "  a ", None, ""], spans=[(0, 2), (4, 6)])
def test_split_fixed_cuts_as_polars_cut(lines: list[str | None], spans: list[tuple[int, int]]) -> None:
    assert _native_cut(lines, spans) == _polars_cut(lines, spans)


def test_split_fixed_cuts_a_tall_column_piece_by_piece() -> None:
    # 60,000 lines in two chunks: past PARALLEL's cells, each chunk's pieces cut on their own threads, in order.
    lines: list[str | None] = [f"{row:05}  x{row % 7}" if row % 11 else f"{row:05} ." for row in range(60_000)]
    frame = pl.concat([pl.DataFrame({"line": lines[:25_000]}), pl.DataFrame({"line": lines[25_000:]})], rechunk=False)
    cut = pl.DataFrame(_native.split_fixed(frame, [(0, 5), (7, 9)]))
    assert (cut.drop("width").rows(), cut["width"].to_list()) == _polars_cut(lines, [(0, 5), (7, 9)])


@pytest.mark.parametrize("spans", [[], [(2, 4), (3, 5)], [(2, 2)], [(4, 6), (0, 2)]])
def test_split_fixed_refuses_spans_out_of_order_overlapping_or_empty(spans: list[tuple[int, int]]) -> None:
    with pytest.raises(ValueError, match="in order, each after the last, none empty"):
        _native.split_fixed(pl.DataFrame({"line": ["abcdef"]}), spans)


def test_split_fixed_refuses_a_frame_of_other_than_one_column() -> None:
    with pytest.raises(ValueError, match="one column of lines"):
        _native.split_fixed(pl.DataFrame({"a": ["x"], "b": ["y"]}), [(0, 1)])


class _Tall(msgspec.Struct, frozen=True):
    a: int
    b: float
    c: str


def test_a_tall_table_typed_piece_by_piece_reads_into_one_chunk_a_column() -> None:
    # 20,000 rows of 3 columns: past PARALLEL's cells, typed in two pieces a column, then made one chunk again.
    body = b"a,b,c\n" + b"".join(b"%d,%d.5,x%d\n" % (row, row, row) for row in range(20_000))
    frame = fr.Reader(_Tall, fr.Csv()).frame(body)
    assert (frame.n_chunks("all"), frame.row(19_999)) == ([1, 1, 1], (19_999, 19_999.5, "x19999"))


_SEPARATOR = st.sampled_from(["", "", "-", "/", " ", ".", ",", "T", "x", "m", "Q", ":"])
_TIME = [st.sampled_from(["%H", "%-H"]), st.sampled_from(["%M", "%-M"])]
_SECOND = st.sampled_from(["%S", "%-S"])


@st.composite
def _format(draw: st.DrawFn, kind: str) -> str:
    """Draw a format of *kind*: its directives in any order, apart by literals of nothing or one character."""
    year = draw(st.sampled_from(["%Y", "%y"]))
    if kind == "period":
        month = draw(st.sampled_from([[], ["%m"], ["%-m"], ["%b"], ["%B"], ["%q"]]))
        directives = draw(st.permutations([year, *month]))
    elif kind == "time":
        directives = draw(
            st.permutations([draw(part) for part in _TIME] + draw(st.sampled_from([[], [draw(_SECOND)]])))
        )
    else:
        month, day = draw(st.sampled_from(["%m", "%-m", "%b", "%B"])), draw(st.sampled_from(["%d", "%-d"]))
        directives = draw(st.permutations([year, month, day]))
        if kind == "datetime" and draw(st.booleans()):
            clock = [draw(part) for part in _TIME] + draw(st.sampled_from([[], [draw(_SECOND)]]))
            directives = [*directives, *clock]
    return "".join(draw(_SEPARATOR) + directive for directive in directives) + draw(_SEPARATOR)


def _written(written_as: str, value: dt.date | dt.datetime | dt.time) -> str:
    """*value* as strftime writes it in *written_as*, for the directives a generated format holds."""
    parts = re.split(r"(%-?.)", written_as)
    fields = {"Y": "year", "y": "year", "m": "month", "b": "month", "B": "month", "q": "month", "d": "day"}
    fields |= {"H": "hour", "M": "minute", "S": "second"}
    out = []
    for at, part in enumerate(parts):
        if at % 2 == 0:
            out.append(part)
            continue
        n = getattr(value, fields[part[-1]])
        names = {"%b": _columns._MONTH_NAMES, "%B": _columns._FULL_MONTH_NAMES}
        out.append(
            f"{n:04}"
            if part == "%Y"
            else f"{n % 100:02}"
            if part == "%y"
            else names[part][n - 1]
            if part in names
            else str((n - 1) // 3 + 1)
            if part == "%q"
            else str(n)
            if part.startswith("%-")
            else f"{n:02}"
        )
    return "".join(out)


_NOISE = st.lists(
    st.sampled_from([*"0123456789", "-", "+", "/", " ", ":", "T", "Q", "m", "Jan", "June", "\u00a0"]), max_size=8
).map("".join)
_VALUES = {
    "date": st.dates(),
    "period": st.dates(),
    "datetime": st.datetimes(),
    "time": st.times(),
}
_DTYPES: dict[str, pl.Date | pl.Datetime | pl.Time] = {
    "date": pl.Date(),
    "period": pl.Date(),
    "datetime": pl.Datetime("us"),
    "time": pl.Time(),
}
_NULL_WORDS: list[list[str] | None] = [None, [], ["ND", "."]]
_Moments = tuple[pl.Date | pl.Datetime | pl.Time, Format, list[str | None], list[str] | None]


@st.composite
def _moments(draw: st.DrawFn) -> _Moments:
    kind = draw(st.sampled_from(["date", "period", "datetime", "time"]))
    formats = draw(st.lists(_format(kind), min_size=1, max_size=3))
    written = Format(formats[0], alternatives=tuple(formats[1:]), end=kind == "period" and draw(st.booleans()))
    near = st.builds(_written, st.sampled_from(formats), _VALUES[kind])
    cell = st.one_of(near, near, _NOISE, st.none(), st.sampled_from(["", "  ", "ND", "."]))
    nulls = draw(st.sampled_from(_NULL_WORDS))
    return _DTYPES[kind], written, draw(st.lists(cell, max_size=8)), nulls


def _moments_alike(
    dtype: pl.Date | pl.Datetime | pl.Time, written: Format, cells: list[str | None], nulls: list[str] | None
) -> None:
    periods = [dtype == pl.Date and not _columns._DAY.search(f) for f in (written.format, *written.alternatives)]
    series = pl.Series("c", cells, pl.String)
    native = _columns._native_moments(series, dtype, written, periods, nulls)
    if native is None:  # a leap second, which the core leaves to polars: every generated format is the core's
        assert "60" in "".join(cell or "" for cell in cells), cells
        return
    text = series if nulls is None else _columns._blank(series, nulls)
    values, wrong = _columns._polars_moments(text, dtype, written, periods)
    # By their physical values: a period of the year 0 reads, and no date of Python's is in that year.
    assert (native[0].dtype, native[0].to_physical().to_list(), native[1].to_list()) == (
        values.dtype,
        values.to_physical().to_list(),
        wrong.to_list(),
    )


@_SETTINGS
@given(_moments())
@example(
    moments=(pl.Datetime("us"), Format("%Y-%m-%d", alternatives=("%-d+%-m%Y",)), ["+10000-01-05", "5+1+10000"], None)
)
@example(
    moments=(
        pl.Date(),
        Format("%Y-%m-%d"),
        ["2026-02-29", "0000-01-01", "2026-1-05", " 2026-01-01", "2024-02-29"],
        None,
    )
)
@example(moments=(pl.Date(), Format("%-m/%-d/%Y"), ["1/5/2026", "01/05/2026", "11/1/2026", "12/31/9999"], ["ND"]))
@example(moments=(pl.Date(), Format("%Y%m%d", alternatives=("%y%m%d",)), ["20260131", "260131", "690101"], None))
@example(moments=(pl.Date(), Format("%Ym%-m"), ["2011m9", "2011m10", "2011m13", "0000m1"], None))
@example(moments=(pl.Date(), Format("%YQ%q", end=True), ["2026Q1", "2026Q4", "2026Q5"], None))
@example(
    moments=(
        pl.Date(),
        Format("%b %Y", alternatives=("%B %Y", "%Y")),
        ["Jan 2026", "May 2026", "2026", "jan 2026"],
        None,
    )
)
@example(moments=(pl.Datetime("us"), Format("%Y-%m-%dT%H:%M:%S"), ["2026-01-01T23:59:59", "2026-01-01T24:00:00"], None))
@example(moments=(pl.Time(), Format("%-H:%M"), ["9:05", "09:05", "23:59", "24:00"], ["."]))
def test_read_moments_reads_as_polars_read(moments: _Moments) -> None:
    _moments_alike(*moments)


def test_read_moments_leaves_a_leap_second_and_a_zone_to_polars() -> None:
    leap = pl.Series("c", ["2026-01-01 23:59:60"], pl.String)
    periods = [False]
    assert _columns._native_moments(leap, pl.Datetime("us"), Format("%Y-%m-%d %H:%M:%S"), periods) is None
    zoned = Format("%Y-%m-%d %H:%M", time_zone="America/New_York")
    assert not _columns._reads_natively(zoned, pl.Datetime("us", "America/New_York"))
    assert not _columns._reads_natively(Format("%j/%Y"), pl.Date())
    assert not _columns._reads_natively(Format("%H:%M:%S.%f"), pl.Time())  # Python's %f, which polars reads as %6f
    assert _columns._reads_natively(Format("%m/%d/%Y", alternatives=("%Y-%m",)), pl.Date())


# --- Workbook: a sheet's every cell, its kind, text and value, in one read ---


def _read(body: bytes, nulls: list[str] | None = None) -> tuple[list[pl.DataFrame], int]:
    """Return the sheet ``S`` of *body* as the native core reads it: its text, kinds, floats and moments, each a frame
    of its columns (the core's one column of them, one after another, cut), and its first column's place.
    """
    cells, raw, first, width = _native.Workbook(body, 1 << 23, 1 << 30).read("S", nulls or [], 1 << 23, 16_384)
    grid, rows = pl.DataFrame(cells), pl.DataFrame(raw).height
    frames = [pl.DataFrame([column.slice(at * rows, rows).alias(str(at)) for at in range(width)]) for column in grid]
    return frames, first


def test_a_workbook_reads_each_cells_kind_text_and_value_at_once() -> None:
    """From row 1 and the first column holding a cell (``B``), a cell of spaces keeping its text and no kind."""
    body = workbook(
        {"S": [[None, "Name", "N"], [None, "a", 1.5], [None, True, dt.datetime(2026, 1, 2, 3, 4, 5)], [None, "  ", 7]]}
    )
    assert _native.Workbook(body, 1 << 23, 1 << 30).sheet_names == ["S"]
    (text, kinds, floats, moments), first = _read(body)
    assert first == 1
    assert text.rows() == [("Name", "N"), ("a", "1.5"), ("true", "2026-01-02 03:04:05"), ("  ", "7")]
    # Each cell's kind is its place among them: text 0, number 1, bool 2, moment 3.
    assert kinds.rows() == [(0, 0), (0, 1), (2, 3), (None, 1)]
    assert floats["1"].to_list() == [None, 1.5, None, 7.0]
    assert moments["1"].to_list() == [None, None, dt.datetime(2026, 1, 2, 3, 4, 5), None]


@pytest.mark.parametrize(
    ("number", "text"),
    [
        (0.1234567891234, "0.1234567891234"),
        (123456789.12345679, "123456789.12345679"),
        (-2.5, "-2.5"),
        (1.5e-7, "0.00000015"),
        (1.234567e-6, "1.234567e-6"),
        (5e-324, "5e-324"),
        (2.0, "2"),
        (-0.0, "-0"),
        (1e23, "99999999999999991611392"),
    ],
)
def test_a_number_cells_text_is_its_shortest_round_trip(number: float, text: str) -> None:
    """Every digit, the shortest text that reads back as its double.

    In plain notation, but past nine decimals of a number under 1e-5.
    """
    (texts, *_), _ = _read(workbook({"S": [["n"], [number]]}))
    assert texts["0"][1] == text
    assert float(text) == number


def test_a_workbooks_refusals_name_the_cell_and_carry_its_row() -> None:
    erred = swapped(workbook({"S": [["n"], [1.5], [2.5]]}), FIRST_SHEET, b"<v>2.5</v>", b"<v>#N/A</v>")
    erred = swapped(erred, FIRST_SHEET, b'<c r="A3">', b'<c r="A3" t="e">')
    with pytest.raises(_native.SheetError) as caught:
        _read(erred)
    message, row = caught.value.args
    assert (message.startswith("the cell A3 holds the error #N/A, which is no value"), row) == (True, 3)
    (text, kinds, *_), _ = _read(erred, ["#N/A"])
    assert (text["0"].to_list(), kinds["0"].to_list()) == (["n", "1.5", None], [0, 1, None])
    day_60 = swapped(workbook({"S": [["d"], [dt.date(2026, 1, 2)]]}), FIRST_SHEET, b"<v>46024</v>", b"<v>60</v>")
    with pytest.raises(_native.SheetError) as caught:
        _read(day_60)
    assert caught.value.args == ("the cell A2 is Excel's day 60, 1900-02-29, which no calendar has", 2)


def test_a_workbooks_sheets_text_is_held_in_all_as_they_are_read() -> None:
    """The text its sheets hold is counted across them, as the cells they span are: a sheet of half the 16 MiB a small
    workbook's sheets hold reads twice, and a third time not.
    """
    rows = "".join(f'<row r="{r}"><c r="A{r}" t="s"><v>0</v></c></row>' for r in range(1, 513))
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    parts = {
        "xl/worksheets/sheet1.xml": f"<worksheet {main}><sheetData>{rows}</sheetData></worksheet>",
        "xl/sharedStrings.xml": f"<sst {main}><si><t>{'a' * 8_192}</t></si></sst>",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(workbook({"S": [["x"]]}))) as source, zipfile.ZipFile(out, "w") as archive:
        for name in source.namelist():
            archive.writestr(name, parts.pop(name, None) or source.read(name))
        for name, part in parts.items():
            archive.writestr(name, part)
    body = out.getvalue()
    book = _native.Workbook(body, 1 << 23, 1 << 30)
    for _ in range(2):
        book.read("S", [], 1 << 23, 16_384)
    with pytest.raises(_native.SheetError) as caught:
        book.read("S", [], 1 << 23, 16_384)
    message, row = caught.value.args
    assert (message.startswith("the cell A1 holds text past the 16777216 bytes"), row) == (True, 1)


def test_a_sheets_rows_raw_text_is_its_cells_holding_a_kind_joined_by_tabs() -> None:
    """Each row's raw text, the native core's, is what ``_raw`` joins of the frames: a cell of spaces alone or an error
    cell a word for none names is empty in it, and its tabs end at its last cell holding a kind, a cell's own too.
    """
    rows = [[None, "Name", "N", None], [None, "  ", 7, "x\t"], [None] * 4, [None, "a", None, None], [None, None, 2.5]]
    erred = swapped(workbook({"S": rows}), FIRST_SHEET, b"<v>2.5</v>", b"<v>#N/A</v>")
    erred = swapped(erred, FIRST_SHEET, b'<c r="C5">', b'<c r="C5" t="e">')
    text, kinds, _, _, raw, first = _excel._sheet(_excel._workbook(erred), "S", ["#N/A"])
    assert (first, raw.name, raw.to_list()) == (1, "raw", ["Name\tN", "\t7\tx", "", "a", ""])
    assert raw.equals(_raw(text, kinds))


class _SdmxObservation(msgspec.Struct, frozen=True, gc=False):
    series_name: Annotated[str, AsWritten()]
    time_period: Annotated[str, AsWritten()]
    obs_value: Annotated[str, AsWritten()]
    obs_status: Annotated[str, AsWritten()]


class _SdmxSeries(msgspec.Struct, frozen=True, gc=False):
    series_name: Annotated[str, AsWritten()]
    freq: Annotated[str, AsWritten()]
    title: Annotated[str, fr.Annotation("Title"), AsWritten()]


def _sdmx_format(stage: type[fr.Sdmx], **settings: typing.Any) -> fr.Sdmx:  # noqa: ANN401 (a stage's settings)
    """Return *stage* reading the tests' messages' D data set: its elements of the prefix x, its series of k."""
    return stage(
        data_set="D",
        root="message:MessageGroup",
        data_set_element="x:DataSet",
        series="k:Series",
        observation="x:Obs",
        annotations="x:Annotations",
        namespaces={"x": "urn:x", "k": "urn:k"},
        **settings,
    )


def _sdmx_reader(
    format: type[fr.Sdmx],  # noqa: A002 (the stage's name)
    *,
    by_series: bool,
    zipped: bool,
    source: fx.Source | None = None,
) -> fr.Reader[typing.Any]:
    """Return a reader of the D data set's cells as written, by series or by observation, bare or as a zip's D.xml."""
    sdmx_format = _sdmx_format(format, rows="series" if by_series else "observations")
    row = _SdmxSeries if by_series else _SdmxObservation
    return fr.Reader(row, sdmx_format, empty=True, source=fr.Zip("D.xml") if zipped else source)


#: The native reader and lxml's, by whether each reads by series and a zip's member.
_SDMX_READERS = {
    (by_series, zipped): (
        _sdmx_reader(fr.Sdmx, by_series=by_series, zipped=zipped),
        _sdmx_reader(Iterparsed, by_series=by_series, zipped=zipped),
    )
    for by_series in (False, True)
    for zipped in (False, True)
}


def _pick(draw: st.DrawFn, faulty: bool, right: Sequence[bytes], wrong: Sequence[bytes], odds: int = 12) -> bytes:  # noqa: FBT001
    """Draw one of *right*, or in a *faulty* message, once in *odds*, one of *wrong*."""
    if faulty and draw(st.integers(0, odds - 1)) == odds - 1:
        return draw(st.sampled_from(wrong))
    return draw(st.sampled_from(right))


#: Attribute values dense in what a reader reads wrong: references, the whitespace XML normalizes, and characters of
#: two and three bytes, which a cut may fall inside.
_SDMX_VALUES = st.sampled_from(
    [b"", b"2026-01", b"1.5", b"A", b"M", b" A ", b"a&amp;b", b"&lt;&#x41;&quot;", b"\xc3\xa9", b"\xe4\xb8\xad",
     b"a\r\nb\tc", b"&#10;", b"&#13;x", b"'"]
)  # fmt: skip
#: Series' keys, from enough that a data set lists one twice now and then.
_SDMX_KEYS = st.sampled_from([b"S%d" % n for n in range(1, 25)] + [b"S\xc3\xa9", b"S&amp;"])
#: Annotation texts: references, CDATA, line ends, whitespace (XML's and NBSP), characters of several bytes.
_SDMX_TEXTS = st.sampled_from(
    [b"T", b"", b"  T ", b"a &amp; b", b"<![CDATA[<c>]]>", b"two\r\nlines", b"&#233;\xc3\xa9", b"&#160;"]
)
#: What may stand between two series of a data set (whitespace, sometimes past a chunk of the native read's, and
#: NBSP, which Python's strip() blanks), and what is no series.
_SDMX_BETWEEN = (
    [b"", b"", b"\n  ", b"\n" + b" " * 70_000, b"&#160;", b"<![CDATA[ ]]>"],
    [b"text", b"<!-- c -->", b"<?pi data?>", b"<x:note/>", b'<x:Obs TIME_PERIOD="1" OBS_VALUE="1" OBS_STATUS="A"/>'],
)
_SDMX_NAMESPACES = (
    b' xmlns:message="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/message"'
    b' xmlns:common="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/common"'
)
#: A header of over a MiB outside any series, far enough past the bound for lxml's reads of 32 KiB to meet it too.
_SDMX_LOOSE = b"<message:Header>" + b"<h/>" * ((1 << 18) + (1 << 15)) + b"</message:Header>"


@st.composite
def _sdmx_attributes(draw: st.DrawFn, faulty: bool, *names: bytes) -> bytes:  # noqa: FBT001
    """Draw each attribute of *names*, the first a key's, in any order; in a *faulty* one, one missing or one more."""
    written = [
        b'%s="%s"' % (names[0], draw(_SDMX_KEYS)),
        *(b'%s="%s"' % (name, draw(_SDMX_VALUES)) for name in names[1:]),
    ]
    if _pick(draw, faulty, [b""], [b"missing"]):
        del written[draw(st.integers(0, len(written) - 1))]
    stray = [b'OBS_CONF="F"', b'xml:lang="en"', b'q:Z="1"', b'k:FREQ="M"']
    written += [
        attribute for attribute in [_pick(draw, faulty, [b"", b"", b"", b'xmlns:y="urn:y"'], stray)] if attribute
    ]
    return b"".join(b" " + attribute for attribute in draw(st.permutations(written)))


def _sdmx_annotations(kinds: list[bytes], text: bytes) -> bytes:
    notes = (
        b"<common:Annotation><common:AnnotationType>" + kind + b"</common:AnnotationType><common:AnnotationText>"
        + text + b"</common:AnnotationText></common:Annotation>"
        for kind in kinds
    )  # fmt: skip
    return b"<x:Annotations>\n" + b"\n".join(notes) + b"</x:Annotations>"


@st.composite
def _sdmx_notes(draw: st.DrawFn, faulty: bool) -> bytes:  # noqa: FBT001
    """Draw a series' annotations: its one Title, as a series of the struct's carries, or in a *faulty* one others."""
    if not _pick(draw, faulty, [b""], [b"other"]):
        return _sdmx_annotations([b"Title"], draw(_SDMX_TEXTS))
    kinds = draw(st.lists(st.sampled_from([b"Title", b"Other", b"Ti<![CDATA[tle]]>"]), max_size=2))
    return draw(st.sampled_from([b"", b"<x:Annotations/>", *sdmx.UNANNOTATED, _sdmx_annotations(kinds, b"T")]))


@st.composite
def _sdmx_observation(draw: st.DrawFn, faulty: bool) -> bytes:  # noqa: FBT001
    tag = _pick(draw, faulty, [b"x:Obs"], [b"Obs", b"y:Obs"])
    attributes = draw(_sdmx_attributes(faulty, b"TIME_PERIOD", b"OBS_VALUE", b"OBS_STATUS"))
    content = _pick(draw, faulty, [b""], [b" ", b"<![CDATA[]]>", b"<x:b/>", b"<!--c-->"])
    return b"<%s%s>%s</%s>" % (tag, attributes, content, tag) if content else b"<%s%s/>" % (tag, attributes)


@st.composite
def _sdmx_series(draw: st.DrawFn, faulty: bool) -> bytes:  # noqa: FBT001
    tag = _pick(draw, faulty, [b"k:Series"], [b"q:Series", b"Series", b"x:Series"])
    attributes = draw(_sdmx_attributes(faulty, b"SERIES_NAME", b"FREQ"))
    notes = draw(_sdmx_notes(faulty))
    observations = [draw(_sdmx_observation(faulty)) for _ in range(draw(st.integers(0, 3)))]
    at = draw(st.integers(0, len(observations)))
    inside = _pick(
        draw, faulty, [b"", b"", b"\n  ", b"<![CDATA[ ]]>"], [b"text", b"&#160;", b"<!--c-->", b"<x:Other/>"]
    )
    content = b"".join(observations[:at]) + inside + b"".join(observations[at:])
    content = content + notes if _pick(draw, faulty, [b""], [b"last"]) else notes + content
    return b"<%s%s>%s</%s>" % (tag, attributes, content, tag)


@st.composite
def _sdmx_data_set(draw: st.DrawFn, faulty: bool) -> bytes:  # noqa: FBT001
    tag = draw(st.sampled_from([b"x:DataSet", b"x:DataSet", b'DataSet xmlns="urn:x"']))
    named = _pick(draw, faulty, [b' id="D"', b' id="D"', b' id="E"'], [b""])
    bound = _pick(draw, faulty, [b' xmlns:k="urn:k"'], [b""])
    series = [draw(_sdmx_series(faulty)) for _ in range(int(_pick(draw, faulty, [b"1", b"2", b"3"], [b"0"])))]
    between = [_pick(draw, faulty, *_SDMX_BETWEEN) for _ in range(len(series) + 1)]
    inside = b"".join(before + one for before, one in zip(between, series, strict=False)) + between[-1]
    return b"<%s%s%s>%s</%s>" % (tag, named, bound, inside, tag.split()[0])


@st.composite
def _sdmx_messages(draw: st.DrawFn) -> tuple[bytes, bool, bool, bool]:
    """Draw a message, whether it is read by series and as a zip's member, and whether it was cut short.

    Two in three are right throughout, so most read to rows; a third hold faults, each piece now and then the wrong
    one, and a sixth of either are cut. One in sixty holds a header past the bound, and is not cut.
    """
    faulty = draw(st.integers(0, 2)) == 2
    root = _pick(draw, faulty, [b"message:MessageGroup"], [b"message:Other", b"x:DataSet"])
    x = _pick(draw, faulty, [b"urn:x"], [b"urn:y"])
    head = _pick(
        draw,
        faulty,
        [b"", b"<message:Header><message:ID>M1</message:ID></message:Header>", b"\n<!-- head -->\n"],
        [b'<k:Series xmlns:k="urn:k"/>', b"<x:Obs/>", b'<x:DataSet id="D"><x:note/></x:DataSet>'],
    )
    loose = draw(st.integers(0, 59)) == 59
    sets = [draw(_sdmx_data_set(faulty)) for _ in range(draw(st.integers(1, 3)))]
    between = [_pick(draw, faulty, [b"", b"\n"], [b"<x:note/>", b"t", b"<!--c-->"]) for _ in sets]
    body = (
        draw(st.sampled_from([b"", b'<?xml version="1.0" encoding="UTF-8"?>\n', b"<!-- head -->"]))
        + b"<" + root + _SDMX_NAMESPACES + b' xmlns:x="' + x + b'">'
        + (_SDMX_LOOSE if loose else b"") + head
        + b"".join(before + one for before, one in zip(between, sets, strict=True))
        + _pick(draw, faulty, [b"", b"\n"], [b"<x:note/>", b"text", b"<!--c-->"])
        + b"</" + root + b">" + draw(st.sampled_from([b"", b"\n", b"<!-- tail -->\n"]))
    )  # fmt: skip
    cut = not loose and draw(st.integers(0, 5)) == 5  # one past the bound is never cut: where it is refused is lxml's
    if cut:
        body = body[: draw(st.integers(1, len(body) - 1))]
    return body, draw(st.booleans()), draw(st.integers(0, 4)) == 4, cut


def _sdmx_outcome(reader: fr.Reader[typing.Any], body: bytes) -> tuple[object, ...]:
    """Return what *reader* reads *body* to: its frame's rows, or its error's type, words, row, label and member."""
    try:
        return ("rows", reader.frame(body).to_dicts())
    except ReadError as e:
        return (type(e), str(e), e.row, e.label, e.member)


_MALFORMED = " is not well-formed XML: "


def _sdmx_alike(native: tuple[object, ...], lxml: tuple[object, ...], *, cut: bool) -> None:
    """Hold a native read's outcome to lxml's: the same rows or error, a message not well-formed in each one's words."""
    if all(isinstance(words, str) and _MALFORMED in words for _, words, *_ in (native, lxml)):
        # Each in its own words, and each cut as cut, but where libxml2 placed the fault of a cut before its end.
        assert native[0] is lxml[0] or (cut and native[0] is TruncatedFileError), (native, lxml)
        assert (str(native[1]).partition(_MALFORMED)[0], *native[2:]) == (
            str(lxml[1]).partition(_MALFORMED)[0],
            *lxml[2:],
        )
    else:
        assert native == lxml


@settings(max_examples=1500, derandomize=True, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_sdmx_messages())
@example(message=(sdmx.message(sdmx.GOOD, sdmx.one(b"S2", sdmx.TWO)), False, False, False))
@example(message=(sdmx.message(sdmx.GOOD, sdmx.GOOD), True, False, False))
@example(message=(sdmx.message(sdmx.GOOD)[:-20], True, True, True))
@example(message=(sdmx.message(sdmx.one(b"S\xc3\xa91", sdmx.TWO))[:292], False, False, True))
@example(message=(sdmx.message(_SDMX_LOOSE + sdmx.GOOD), False, False, False))
@example(message=(sdmx.message(sdmx.GOOD, b"\n" + b" " * 70_000, sdmx.GOOD.replace(b"S1", b"S2")), True, True, False))
def test_read_sdmx_reads_as_lxml_read(message: tuple[bytes, bool, bool, bool]) -> None:
    body, by_series, zip_member, cut = message
    if b"<![CDATA[" in body and etree.LIBXML_VERSION < (2, 14):
        return  # a libxml2 before 2.14 (lxml's Windows wheels) reads a CDATA section otherwise: an empty one as none
    data = zipped(("D.xml", body, zipfile.ZIP_DEFLATED)) if zip_member else body
    native, lxml = (_sdmx_outcome(reader, data) for reader in _SDMX_READERS[by_series, zip_member])
    _sdmx_alike(native, lxml, cut=cut)


def _in_header(markup: bytes) -> bytes:
    """Return a message whose header holds *markup*, then its one series."""
    return sdmx.message(sdmx.GOOD).replace(
        b"<x:DataSet", b"<message:Header>" + markup + b"</message:Header><x:DataSet", 1
    )


#: What libxml2 refuses that quick-xml lets through, and what it reads beside it: each read alike by the core.
_XML = {
    "an attribute twice": _in_header(b'<x:h a="1" a="2"/>'),
    "attributes not apart": _in_header(b'<x:h a="1"b="2"/>'),
    "an attribute of no value": _in_header(b"<a b/>"),
    "a value not quoted": _in_header(b"<a b=1/>"),
    "a < in a value": _in_header(b'<x:h a="<"/>'),
    "a > in a value": _in_header(b'<x:h a=">"/>'),
    "]]> in text": _in_header(b"a]]>b"),
    "]]> as a reference": _in_header(b"a]]&gt;b"),
    "no name": _in_header(b"<1h/>"),
    "a name's character": _in_header(b"<h\xc3\x97/>"),
    "a name's letter": _in_header(b"<h\xc3\xa9/>"),
    "a control character": _in_header(b"\x01"),
    "U+FFFE": _in_header(b"\xef\xbf\xbe"),
    "NEL and C1": _in_header(b"\xc2\x85\xc2\x80"),
    "&#0;": _in_header(b"&#0;"),
    "a surrogate": _in_header(b"&#xD800;"),
    "past U+10FFFF": _in_header(b"&#x110000;"),
    "&#X41;": _in_header(b"&#X41;"),
    "&#x41;": _in_header(b"&#x41;&#65;"),
    "an entity undeclared": _in_header(b"&foo;"),
    "an & alone": _in_header(b"a & b"),
    "-- in a comment": _in_header(b"<!-- a -- b -->"),
    "---> closing a comment": _in_header(b"<!-- a --->"),
    "<!--->": _in_header(b"<!--->"),
    "an empty comment": _in_header(b"<!---->"),
    "a processing instruction of xml": _in_header(b'<?xml version="1.0"?>'),
    "of XmL": _in_header(b"<?XmL a?>"),
    "of xml-stylesheet": _in_header(b"<?xml-stylesheet a?>"),
    "of no target": _in_header(b"<? a?>"),
    "of a colon": _in_header(b"<?a:b c?>"),
    "<!foo>": _in_header(b"<!foo>"),
    "< a/>": _in_header(b"< a/>"),
    "<a/ >": _in_header(b"<a/ >"),
    "an end tag apart": sdmx.message(sdmx.GOOD).replace(b"</x:DataSet>", b"</ x:DataSet>"),
    "an end tag's space": sdmx.message(sdmx.GOOD).replace(b"</x:DataSet>", b"</x:DataSet \n>"),
    "spaces about =": _in_header(b"<x:h a = '1\"' />"),
    "an end tag of another": _in_header(b"<a></b>"),
    "an end tag of none": _in_header(b"</a>"),
    "254 deep": _in_header(b"<a>" * 254 + b"</a>" * 254),
    "255 deep": _in_header(b"<a>" * 255 + b"</a>" * 255),
    "bytes not UTF-8": _in_header(b"\xff"),
    "a CDATA section before the root": b"<![CDATA[x]]>" + sdmx.message(sdmx.GOOD),
    "a CDATA section in the root": sdmx.message(sdmx.GOOD).replace(b"<x:DataSet", b"<![CDATA[x]]><x:DataSet", 1),
    "text before the root": b"x" + sdmx.message(sdmx.GOOD),
    "a reference before the root": b"&#32;" + sdmx.message(sdmx.GOOD),
    "text after it": sdmx.message(sdmx.GOOD) + b"x",
    "an element after it": sdmx.message(sdmx.GOOD) + b"<a/>",
    "a comment after it": sdmx.message(sdmx.GOOD) + b"<!--a-->",
    "a processing instruction before it": b"<?pi a?>" + sdmx.message(sdmx.GOOD),
    "a byte order mark": b"\xef\xbb\xbf" + sdmx.message(sdmx.GOOD),
    "a declaration later": b" <?xml version='1.0'?>" + sdmx.message(sdmx.GOOD),
    "of no version": b"<?xml encoding='UTF-8'?>" + sdmx.message(sdmx.GOOD),
    "of version 1.5": b"<?xml version='1.5'?>" + sdmx.message(sdmx.GOOD),
    "of version 1.": b'<?xml version="1."?>' + sdmx.message(sdmx.GOOD),
    "of version 2.0": b"<?xml version='2.0'?>" + sdmx.message(sdmx.GOOD),
    "of version 10.0": b"<?xml version='10.0'?>" + sdmx.message(sdmx.GOOD),
    "of no encoding name": b"<?xml version='1.0' encoding='9x'?>" + sdmx.message(sdmx.GOOD),
    "of utf-8": b"<?xml version='1.0' encoding='utf-8'?>" + sdmx.message(sdmx.GOOD),
    "of UTF8": b"<?xml version='1.0' encoding='UTF8'?>" + sdmx.message(sdmx.GOOD),
    "not apart": b"<?xml version='1.0'encoding='UTF-8'?>" + sdmx.message(sdmx.GOOD),
    "of an = missing": b"<?xml version '1.0'?>" + sdmx.message(sdmx.GOOD),
    "of a value not quoted": b"<?xml version=1.0?>" + sdmx.message(sdmx.GOOD),
    "of a value not closed": b"<?xml version='1.0?>" + sdmx.message(sdmx.GOOD),
    "standing alone": b"<?xml version='1.0' standalone='yes' ?>" + sdmx.message(sdmx.GOOD),
    "standing maybe": b"<?xml version='1.0' standalone='maybe'?>" + sdmx.message(sdmx.GOOD),
    "of more": b"<?xml version='1.0' foo='bar'?>" + sdmx.message(sdmx.GOOD),
    "out of order": b"<?xml version='1.0' standalone='yes' encoding='UTF-8'?>" + sdmx.message(sdmx.GOOD),
    "two roots": sdmx.message(sdmx.GOOD) * 2,
    "a declaration alone": b"<?xml version='1.0'?>",
    "a prefix bound to no namespace": _in_header(b"<x:h xmlns:p=''/>"),
    "xml bound elsewhere": _in_header(b'<x:h xmlns:xml="urn:o"/>'),
    "xml bound to its own": _in_header(b'<x:h xmlns:xml="http://www.w3.org/XML/1998/namespace" xml:lang="en"/>'),
    "xmlns bound": _in_header(b'<x:h xmlns:xmlns="urn:o"/>'),
    "the default namespace xml's": _in_header(b'<h xmlns="http://www.w3.org/XML/1998/namespace"/>'),
    "xmlns' namespace": _in_header(b'<h xmlns="http://www.w3.org/2000/xmlns/"/>'),
    "a prefix of xmlns' namespace": _in_header(b'<h xmlns:p="http://www.w3.org/2000/xmlns/"/>'),
    "a prefix of xml's": _in_header(b'<h xmlns:p="http://www.w3.org/XML/1998/namespace"/>'),
    "no default namespace": _in_header(b'<h xmlns=""/>'),
    "a namespace's reference": _in_header(b'<p:h xmlns:p="urn:a&amp;b"/>'),
    "xmlns:": _in_header(b'<x:h xmlns:="urn:o"/>'),
    "xmlns:a:b": _in_header(b'<x:h xmlns:a:b="urn:o"/>'),
    "a name of two colons": _in_header(b"<x:a:b/>"),
    "an attribute's name of two colons": _in_header(b'<x:h a:b:c="1"/>'),
    ":a": _in_header(b"<:a/>"),
    "a:": _in_header(b"<a:/>"),
    "a:1": _in_header(b"<a:1/>"),
    "xmlns:a": _in_header(b"<xmlns:a/>"),
    "xml:a": _in_header(b"<xml:a/>"),
    "an element's prefix bound to none": _in_header(b"<q:a/>"),
    "an attribute's prefix bound to none": _in_header(b'<x:h q:a="1"/>'),
    "one attribute under two prefixes": _in_header(b'<x:h xmlns:p="urn:q" xmlns:r="urn:q" p:a="1" r:a="2"/>'),
    "a series' attribute under two prefixes": sdmx.message(
        sdmx.GOOD.replace(b'FREQ="M"', b'FREQ="M" xmlns:p="urn:q" xmlns:r="urn:q" p:a="1" r:a="2"')
    ),
    "a namespace fault, then a series' fault": sdmx.message(sdmx.GOOD.replace(b"SERIES_NAME", b"NAME")).replace(
        b"<x:DataSet", b"<message:Header><q:a/></message:Header><x:DataSet", 1
    ),
    "a namespace fault, then a cut": _in_header(b"<q:a/>")[:-20],
    "a namespace fault, then a fault of the XML": _in_header(b"<q:a/><")[:-20],
}


#: The faults a libxml2 before 2.14 reads otherwise, as lxml's Windows wheels bundle one: it nests 255 elements, and
#: calls text after the root a cut message. The native kernel holds 2.14's reading, so there it is held to that alone.
_READ_OTHERWISE_BEFORE_2_14: typing.Final = frozenset({"255 deep", "text after it"})


@pytest.mark.parametrize("name", _XML.keys())
def test_read_sdmx_reads_and_refuses_xml_as_libxml2_does(name: str) -> None:
    for by_series in (False, True):
        native, lxml = (_sdmx_outcome(reader, _XML[name]) for reader in _SDMX_READERS[by_series, False])
        if name in _READ_OTHERWISE_BEFORE_2_14 and etree.LIBXML_VERSION < (2, 14):
            assert native[0] is ReadError, native
            assert _MALFORMED in str(native[1]), native
            continue
        _sdmx_alike(native, lxml, cut=False)


class _Trickled(io.BytesIO):
    """A message's stream that returns a byte a read, as a stream may: every byte a chunk of its own."""

    @typing.override
    def read(self, size: int | None = -1, /) -> bytes:
        return super().read(min(1, size) if size is not None and size >= 0 else 1)


class _Trickling:
    """A source of the body, as a stream of a byte a read."""

    def open(self, body: bytes, read: fx.ReadContext) -> contextlib.AbstractContextManager[io.BytesIO]:
        del read
        return contextlib.nullcontext(_Trickled(body))


@pytest.mark.parametrize("body", [*_XML.values(), b"\xef\xbb\xbf" + sdmx.message(sdmx.GOOD), b"\xef\xbb"])
def test_read_sdmx_reads_a_stream_of_a_byte_a_read_as_it_reads_the_body(body: bytes) -> None:
    for by_series in (False, True):
        whole, trickled = (
            _sdmx_reader(fr.Sdmx, by_series=by_series, zipped=False, source=source) for source in (None, _Trickling())
        )
        assert _sdmx_outcome(trickled, body) == _sdmx_outcome(whole, body)


@pytest.mark.parametrize(
    "observation",
    [b'<x:Obs TIME_PERIOD="1" OBS_VALUE="2" OBS_STATUS="A"/>', b'<x:Obs TIME_PERIOD="1" OBS_VALUE="2"/>'],
    ids=["three attributes", "two"],
)
def test_read_sdmx_reads_two_fields_of_one_attribute_as_lxml_read(observation: bytes) -> None:
    # names writes obs_value's and obs_status's attribute OBS: lxml's paths read it for both, and counted three a row.
    def first_word(label: str) -> str:
        return label.partition("_")[0].upper()

    body = sdmx.message(sdmx.one(b"S1", observation * 2)).replace(b"SERIES_NAME", b"SERIES")
    body = body.replace(b"TIME_PERIOD", b"TIME").replace(b"OBS_VALUE", b"OBS").replace(b"OBS_STATUS", b"X")
    native, lxml = (
        _sdmx_outcome(fr.Reader(_SdmxObservation, _sdmx_format(stage, names=first_word)), body)
        for stage in (fr.Sdmx, Iterparsed)
    )
    assert native == lxml
    assert native[0] == ("rows" if b"X=" in body else UnknownLayoutError), native


def test_read_sdmx_refuses_a_read_of_no_column() -> None:
    spec: dict[str, object] = dict.fromkeys(
        ["root", "data_set", "series", "observation", "annotations", "annotation", "annotation_type"], ("", "")
    )
    spec |= {"annotation_text": ("", ""), "id_attribute": "", "read": "", "columns": []}
    with pytest.raises(ValueError, match=r"^one column at least: the series' key$"):
        _native.read_sdmx(io.BytesIO(b""), spec | {"by_series": False, "loose": 1})


# --- check_xls: an .xls's bound, held to the Python reading it ports ---


def _biff(kind: int, data: bytes) -> bytes:
    return struct.pack("<HH", kind, len(data)) + data


#: A row or a column near the others, mostly, and anywhere, sometimes.
_PLACES = st.one_of(*[st.integers(0, 6)] * 4, st.integers(0, 65_535))
#: A shared string's characters: compressed bytes, and UTF-16 ones past them, none a byte order mark's first.
_CHARACTERS = st.text(alphabet="azAZ09 \u00e9\u00ff\u03a9\u65e5", max_size=12)


def _latin(text: str) -> bool:
    """Return whether each of *text*'s characters is Latin-1's, a byte compressed."""
    return all(ord(c) < 256 for c in text)


def _rich(text: str, *, high: bool, runs: int, extra: int) -> bytes:
    """Return an XLUnicodeRichExtendedString of *text*, its formatting *runs* and *extra* bytes after it."""
    flags = high | (runs > 0) << 3 | (extra > 0) << 2
    head = struct.pack("<HB", len(text), flags) + (struct.pack("<H", runs) if runs else b"")
    head += struct.pack("<I", extra) if extra else b""
    body = text.encode("utf-16-le") if high else text.encode("latin-1")
    return head + body + bytes(4 * runs + extra)


@st.composite
def _sst(draw: st.DrawFn) -> tuple[bytes, int]:
    """Return an SST record of shared strings, read on into CONTINUE records where it is cut, and its strings' count.

    A cut inside a string's characters writes the next part's flags, as Excel does, perhaps the other width.
    """
    strings = draw(st.lists(st.tuples(_CHARACTERS, st.booleans(), st.integers(0, 2), st.integers(0, 6)), max_size=6))
    parts, data = [], struct.pack("<II", len(strings), len(strings))
    for text, high, runs, extra in strings:
        wide = high or not _latin(text)
        string = _rich(text, high=wide, runs=runs, extra=extra)
        if len(text) > 1 and draw(st.integers(0, 4)) == 0:  # its characters cut in two at a character
            head = len(string) - len(text) * (1 + wide) - 4 * runs - extra
            first, rest = text[: len(text) // 2], text[len(text) // 2 :]
            parts.append(data + string[: head + (1 + wide) * len(first)])
            wide = draw(st.booleans()) or not _latin(rest)
            data = bytes([wide]) + rest.encode("utf-16-le" if wide else "latin-1") + bytes(4 * runs + extra)
        else:
            data += string
    parts.append(data)
    record = _biff(0x00FC, parts[0]) + b"".join(_biff(0x003C, part) for part in parts[1:])
    return record, len(strings)


_SHARED_TOKENS = st.builds(lambda size: bytes([0x17, size, 0]) + b"a" * size, st.integers(1, 30))
_CELLS = st.one_of(
    st.builds(lambda row, at: _biff(0x0203, struct.pack("<HHHd", row, at, 0, 1.0)), _PLACES, _PLACES),
    st.builds(
        lambda row, at, index: _biff(0x00FD, struct.pack("<HHHI", row, at, 0, index)),
        _PLACES,
        _PLACES,
        st.integers(0, 7),
    ),
    st.builds(
        lambda row, at, size: _biff(0x00FD, struct.pack("<HHH", row, at, 0) + bytes(size)),
        _PLACES,
        _PLACES,
        st.integers(0, 3),
    ),
    st.builds(lambda row, at: _biff(0x0006, struct.pack("<HHH", row, at, 0) + bytes(16)), _PLACES, _PLACES),
    st.builds(  # a cell of a shared formula: its tokens a PtgExp
        lambda row, at: _biff(0x0006, struct.pack("<HHH", row, at, 0) + bytes(14) + struct.pack("<HBHH", 5, 1, 0, 0)),
        _PLACES,
        _PLACES,
    ),
    st.builds(  # a ShrFmla or an Array: a range, narrow or wide, and its formula's tokens
        lambda kind, first, last, tokens: _biff(
            kind, struct.pack("<HHBB", 0, 9, first, last) + bytes(2 if kind == 0x04BC else 6) + tokens
        ),
        st.sampled_from([0x04BC, 0x0221]),
        st.integers(0, 255),
        st.integers(0, 255),
        st.one_of(st.just(b""), _SHARED_TOKENS),
    ),
    st.just(_biff(0x0207, struct.pack("<HB", 1, 0) + b"x")),
    st.builds(  # a MULRK of a run its last column states, or wraps to, or does not
        lambda row, first, stated, count: _biff(
            0x00BD, struct.pack("<HH", row, first) + bytes(6 * count) + struct.pack("<H", stated)
        ),
        _PLACES,
        _PLACES,
        _PLACES,
        st.integers(0, 8),
    ),
    st.builds(lambda size: _biff(0x0200, bytes(size)), st.integers(0, 16)),
    st.builds(
        lambda kind, size: _biff(kind, bytes(size)),
        st.sampled_from([0x0203, 0x00BD, 0x0006, 0x0001, 0x003C]),
        st.integers(0, 5),
    ),
    st.just(_biff(0x0809, bytes(16))),  # a substream nested in the sheet opens, an embedded chart's
    st.just(_biff(0x000A, b"")),  # and closes, or the sheet ends
)


@st.composite
def _xls_bodies(draw: st.DrawFn) -> tuple[bytes, bytes]:
    """Return a compound document of a generated BIFF8 workbook stream, as the builder lays it out, and the stream.

    Its globals hold its shared strings, perhaps after a CODEPAGE of UTF-16, Excel 97's; its streams are named as an
    Excel 97 or 95 workbook's, in any case, or otherwise.
    """
    sheets = draw(st.lists(st.lists(_CELLS, max_size=8), max_size=4))
    ends = [draw(st.integers(0, 4)) > 0 for _ in sheets]  # most sheets end with their EOF
    parts = [
        _biff(0x0809, bytes(16)) + b"".join(cells) + _biff(0x000A, b"") * end
        for cells, end in zip(sheets, ends, strict=True)
    ]
    sst, _ = draw(_sst())
    globals_ = draw(st.sampled_from([b"", _biff(0x0042, struct.pack("<H", 1200))])) + sst
    head = 24 + 13 * len(parts) + len(globals_)  # a BOF, a BOUNDSHEET for each sheet, the strings, an EOF
    places, at = [], head
    for part in parts:  # mostly where the sheet is; in the globals, inside the sheet before, past the stream, else
        places.append(draw(st.sampled_from([at] * 8 + [0, head - 1, max(head, at - 3), 1 << 31])))
        at += len(part)
    bounds = b"".join(_biff(0x0085, struct.pack("<IBBBB", place, 0, 0, 1, 0) + b"S") for place in places)
    stream = _biff(0x0809, bytes(16)) + bounds + globals_
    stream += _biff(0x000A, b"") * (draw(st.integers(0, 4)) > 0) + b"".join(parts)
    if draw(st.integers(0, 4)) == 0:  # cut short
        stream = stream[: draw(st.integers(0, len(stream)))]
    shift, name = draw(st.sampled_from([9, 9, 12])), draw(st.sampled_from(["Workbook", "wOrKbOoK", "BOOK", "Bookx"]))
    streams = {name: stream} if shift == 9 else {name: stream, "x": b"tiny"}
    return compound(streams, shift=shift, difat=draw(st.booleans()) and shift == 9), stream if name != "Bookx" else b""


def _two_squares() -> bytes:
    """Return a workbook stream of two sheets, each of 2 rows by 2 columns: 8 cells in all."""
    square = _biff(0x0809, bytes(16)) + _biff(0x0203, bytes(14)) + _biff(0x0203, struct.pack("<HHHd", 1, 1, 0, 1.0))
    square += _biff(0x000A, b"")
    places = [50, 50 + len(square)]
    bounds = b"".join(_biff(0x0085, struct.pack("<IBBBB", place, 0, 0, 1, 0) + b"S") for place in places)
    return _biff(0x0809, bytes(16)) + bounds + _biff(0x000A, b"") + square * 2


@settings(max_examples=2000, derandomize=True, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@example((compound({"Workbook": _two_squares()}), _two_squares()), 7, 2)  # the sheets past the cells in all
@example((compound({"Workbook": _two_squares()}), _two_squares()), 8, 2)  # at them
@example((compound({"Workbook": bytes(5_000)}, shift=12), bytes(5_000)), 8, 2)  # a version 4 document
@given(_xls_bodies(), st.one_of(st.integers(1, 60), st.integers(60, 200)), st.integers(1, 32))
def test_check_xls_walks_the_stream_as_the_python_reading_it_ports_does(
    built: tuple[bytes, bytes], cells: int, columns: int
) -> None:
    """The same words for each workbook refused, under these caps; each passed passed alike.

    The stream is read from the document by cfb, as calamine reads it: the builder's, the one it wrote.
    """
    body, stream = built
    with mock.patch.object(_excel, "_SPAN_MAX", cells), mock.patch.object(_excel, "_COLUMNS_MAX", columns):
        try:
            xls_bound.check(stream, len(body))
        except ReadError as e:
            expected = e.args[0]
        else:
            expected = None
    assert _native.check_xls(body, cells, columns) == expected


def _naming(strings: bytes, cells: int, globals_: bytes = b"") -> tuple[bytes, bytes]:
    """Return a workbook of the SST record *strings*, after *globals_*, and *cells* LABELSSTs naming its first."""
    labels = b"".join(_biff(0x00FD, struct.pack("<HHHI", row, 0, 0, 0)) for row in range(cells))
    sheet = _biff(0x0809, bytes(16)) + labels + _biff(0x000A, b"")
    head = 24 + 13 + len(globals_) + len(strings)
    place = _biff(0x0085, struct.pack("<IBBBB", head, 0, 0, 1, 0) + b"S")
    stream = _biff(0x0809, bytes(16)) + place + globals_ + strings + _biff(0x000A, b"") + sheet
    return compound({"Workbook": stream}), stream


def _sst_of(*parts: bytes) -> bytes:
    """Return an SST record of one string, its data *parts*: the record's, then each CONTINUE record's."""
    return _biff(0x00FC, struct.pack("<II", 1, 1) + parts[0]) + b"".join(_biff(0x003C, part) for part in parts[1:])


_TEXT = 1 << 24  # the bound's text, a workbook under 64 KiB's
_ASCII = _sst_of(struct.pack("<HB", 8192, 0) + b"a" * 8192)
_CUT = _sst_of(struct.pack("<HB", 8192, 0) + b"a" * 4096, b"\x01" + "a".encode("utf-16-le") * 4096)
_LATIN = _sst_of(struct.pack("<HB", 4096, 0) + b"\xe9" * 4096)  # each character two bytes of UTF-8


@pytest.mark.parametrize("strings", [_ASCII, _CUT, _LATIN], ids=["one record", "cut, then UTF-16", "Latin-1"])
def test_check_xls_holds_a_shared_strings_text_as_the_python_reading_does(strings: bytes) -> None:
    """8,192 bytes of UTF-8 named by 1,024 cells, counted twice, are the 16 MiB a small workbook is read to.

    One more is past them, in the native core and in the Python reading alike.
    """
    outcomes = []
    for cells in (1023, 1024, 1025):
        body, stream = _naming(strings, cells)
        try:
            xls_bound.check(stream, len(body))
        except ReadError as e:
            expected = e.args[0]
        else:
            expected = None
        assert _native.check_xls(body, 1 << 23, 16_384) == expected
        outcomes.append(expected)
    assert outcomes[:2] == [None, None]
    assert outcomes[2] == (
        f"the workbook's shared strings and shared formulas make past the {_TEXT} bytes of text a workbook of"
        f" {len(_naming(strings, 1025)[0])} bytes is read to, a shared string counted twice a cell naming it"
    )


@pytest.mark.parametrize(
    ("codepage", "length"),
    [(1252, 2 * 8192), (65001, 2 * 8192), (1201, 3 * 8192)],
    ids=["1252, each byte a character and a NUL", "UTF-8 alike", "UTF-16BE, each byte U+6100"],
)
def test_check_xls_decodes_a_shared_string_by_its_code_page_as_calamine_does(codepage: int, length: int) -> None:
    """A compressed string under another code page: calamine gives each byte a high byte of 0 and decodes the pair.

    The cell calamine reads holds the text the bound counts.
    """
    globals_ = _biff(0x0042, struct.pack("<H", codepage))
    body, _ = _naming(_ASCII, 1, globals_)
    (text, *_), _ = _read(body)
    assert len(text["0"][0].encode()) == length
    cells = _TEXT // (2 * length)
    assert _native.check_xls(_naming(_ASCII, cells, globals_)[0], 1 << 23, 16_384) is None
    assert _native.check_xls(_naming(_ASCII, cells + 1, globals_)[0], 1 << 23, 16_384) is not None


def test_check_xls_counts_a_shared_formulas_bytes_for_each_cell_calamine_decodes_it_for() -> None:
    """A shared formula, which calamine 0.39 decodes for each cell of its range as it opens the workbook: 60 KB a cell.

    Each cell is counted the formula's bytes and the wide ranges calamine scans to find it, in both readings.
    """
    tokens = (bytes([0x17, 255, 0]) + b"a" * 255) * 233  # 233 strings of 255 characters, 60,114 bytes
    shared = _biff(0x04BC, struct.pack("<HHBBBB", 0, 5000, 0, 0, 0, 0) + struct.pack("<H", len(tokens)) + tokens)
    wide = _biff(0x0221, struct.pack("<HHBB", 0, 5000, 0, 200) + bytes(6) + b"\x17\x01\x00a")
    outcomes = []
    for cells in (100, 400):
        formulas = b"".join(
            _biff(0x0006, struct.pack("<HHH", row, 0, 0) + bytes(14) + struct.pack("<HBHH", 5, 1, 0, 0))
            for row in range(cells)
        )
        sheet = _biff(0x0809, bytes(16)) + shared + wide + formulas + _biff(0x000A, b"")
        place = _biff(0x0085, struct.pack("<IBBBB", 37, 0, 0, 1, 0) + b"S")
        stream = _biff(0x0809, bytes(16)) + place + _biff(0x000A, b"") + sheet
        body = compound({"Workbook": stream})
        try:
            xls_bound.check(stream, len(body))
        except ReadError as e:
            expected = e.args[0]
        else:
            expected = None
        assert _native.check_xls(body, 1 << 23, 16_384) == expected
        outcomes.append(expected)
    assert outcomes[0] is None
    assert (outcomes[1] or "").startswith("the workbook's shared strings and shared formulas make past the 19136512")
