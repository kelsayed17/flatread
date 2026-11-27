"""The native core held to its oracles: ``flatread._native.split_csv`` against Python's ``csv`` module.

``_reference`` is how flatread split delimited text before the native core: ``csv.reader`` over the body's lines split
at LF, a lone CR read as a cell's text through a stand-in character. Hypothesis generates bodies dense in what a
tokenizer can get wrong (separators, quotes, CR, LF, a multi-byte separator) and the two must agree on every cell,
width, raw line and line number, or refuse the same body with the same words at the same row.
"""

import csv
import re

import polars as pl
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from flatread import _native

_LONE_CR = re.compile(r"\r(?!\n)")


def _reference(text: str, separator: str, quote: str | None, *, strict: bool) -> tuple[object, ...]:
    """Split *text* as flatread 0.5.0's ``Csv._whole(parse=False)`` did: cells, widths, raw text, line numbers."""
    lone = _LONE_CR.search(text) is not None
    stand_in = next(chr(c) for c in range(0xE000, 0xF900) if chr(c) not in text) if lone else ""
    split = (_LONE_CR.sub(stand_in, text) if lone else text).split("\n")
    lines = [line + "\n" for line in split[:-1]] + ([split[-1]] if split[-1] else [])
    quoting = csv.QUOTE_NONE if quote is None else csv.QUOTE_MINIMAL
    reader = csv.reader(lines, delimiter=separator, quotechar=quote or '"', quoting=quoting, strict=strict)
    rows: list[list[str | None]] = []
    ends: list[int] = []
    try:
        for cells in reader:
            ends.append(reader.line_num)
            rows.append([(cell.replace(stand_in, "\r") if lone else cell) or None for cell in cells] or [None])
    except csv.Error as e:
        return str(e), len(rows) + 1, "unexpected end of data" in str(e)
    starts = [1, *(end + 1 for end in ends[:-1])]
    raw = ["".join(lines[start - 1 : end]).rstrip("\r\n") for start, end in zip(starts, ends, strict=True)]
    if lone:
        raw = [line.replace(stand_in, "\r") for line in raw]
    return rows, [len(row) for row in rows], raw, starts


def _native_split(text: str, separator: str, quote: str | None, *, strict: bool) -> tuple[object, ...]:
    try:
        table = pl.DataFrame(_native.split_csv(text.encode(), separator, quote, strict))
    except _native.SplitError as e:
        message, row, cut = e.args
        return message, row, cut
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


def test_split_csv_refuses_a_separator_of_two_characters() -> None:
    with pytest.raises(ValueError, match="one character"):
        _native.split_csv(b"a", ",,", '"', True)  # noqa: FBT003


def test_split_csv_refuses_a_body_not_utf8() -> None:
    with pytest.raises(ValueError, match="not UTF-8"):
        _native.split_csv(b"\xff", ",", '"', True)  # noqa: FBT003
