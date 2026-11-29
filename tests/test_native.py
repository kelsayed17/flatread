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
"""

import csv
import datetime as dt
import math
import re
import typing

import msgspec
import polars as pl
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

import flatread as fr
from flatread import _columns, _native
from flatread.fields import Format
from tests.support.workbooks import FIRST_SHEET, swapped
from tests.support.xlsx import workbook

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
    text: str, separator: str, quote: str | None, *, strict: bool, closing: str | None = None
) -> tuple[object, ...]:
    try:
        table = pl.DataFrame(_native.split_csv(text.encode(), separator, quote, strict, closing))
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


def test_split_csv_refuses_a_separator_of_two_characters() -> None:
    with pytest.raises(ValueError, match="one character"):
        _native.split_csv(b"a", ",,", '"', True)  # noqa: FBT003


def test_split_csv_refuses_a_closing_of_another_word() -> None:
    with pytest.raises(ValueError, match=r"^a closing separator is always or sometimes, not never$"):
        _native.split_csv(b"a", ",", '"', True, "never")  # noqa: FBT003


def test_split_csv_refuses_a_body_not_utf8() -> None:
    with pytest.raises(UnicodeDecodeError, match="can't decode byte 0xff in position 0"):
        _native.split_csv(b"\xff", ",", '"', True)  # noqa: FBT003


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
    periods = [dtype == pl.Date and not _columns._DAY.search(f) for f in (written.strptime, *written.alternatives)]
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
    *frames, first = _native.Workbook(body).read("S", nulls or [], 1 << 23, 16_384)
    return [pl.DataFrame(frame) for frame in frames], first


def test_a_workbook_reads_each_cells_kind_text_and_value_at_once() -> None:
    """From row 1 and the first column holding a cell (``B``), a cell of spaces holding nothing, as an empty one."""
    body = workbook(
        {"S": [[None, "Name", "N"], [None, "a", 1.5], [None, True, dt.datetime(2026, 1, 2, 3, 4, 5)], [None, "  ", 7]]}
    )
    assert _native.Workbook(body).sheet_names == ["S"]
    (text, kinds, floats, moments), first = _read(body)
    assert first == 1
    assert text.rows() == [("Name", "N"), ("a", "1.5"), ("true", "2026-01-02 03:04:05"), (None, "7")]
    assert kinds.rows() == [("text", "text"), ("text", "number"), ("bool", "moment"), (None, "number")]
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
    assert (text["0"].to_list(), kinds["0"].to_list()) == (["n", "1.5", None], ["text", "number", None])
    day_60 = swapped(workbook({"S": [["d"], [dt.date(2026, 1, 2)]]}), FIRST_SHEET, b"<v>46024</v>", b"<v>60</v>")
    with pytest.raises(_native.SheetError) as caught:
        _read(day_60)
    assert caught.value.args == ("the cell A2 is Excel's day 60, 1900-02-29, which no calendar has", 2)
