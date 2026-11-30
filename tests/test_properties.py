"""Properties over generated bodies: a read returns the rows written, or raises ``ReadError``, and nothing else.

The README promises that no other exception escapes a read. The other suites test that on bodies picked by hand; here
hypothesis generates them: tables written by Python's :mod:`csv` and as workbooks, read back exactly; those tables cut,
flipped and spliced; and bytes of no format at all.
"""

import contextlib
import csv
import dataclasses
import io
import math
import os
import re
import typing
import warnings
import zipfile
from typing import TYPE_CHECKING, Annotated, Literal
from unittest import mock

import msgspec
import polars as pl
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import flatread as fr
from flatread._columns import _ASSERTIONS, _translated, _whole
from flatread._reports import _alternation
from flatread.errors import ReadError
from flatread.fields import Label
from tests.support.xlsx import workbook

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

# Each property reads 100 small bodies, the same ones on every run (derandomize), so CI is repeatable; set
# FLATREAD_PROPERTY_EXAMPLES to read more, each run drawing new ones.
_EXAMPLES = int(os.environ.get("FLATREAD_PROPERTY_EXAMPLES", "0"))
_SETTINGS = settings(
    max_examples=_EXAMPLES or 100,
    derandomize=not _EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


class _Row(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    count: Annotated[int | None, Label("Count")]
    share: Annotated[float | None, Label("Share")]
    held: Annotated[bool | None, Label("Held")]


_LABELS = ["Name", "Count", "Share", "Held"]

# Text a publisher writes in a cell: any printable character and a quote or separator among them, no line ending, no
# cell of spaces alone (a reader reads one as empty) and none with spaces around it (a sheet keeps them, CSV too).
_TEXT = st.text(st.characters(codec="utf-8", exclude_categories=("Cc", "Cs", "Zl", "Zp")), min_size=1, max_size=12)
_NAMES = _TEXT.filter(lambda text: text.strip() == text)
_ROWS = st.lists(
    st.builds(
        _Row,
        name=_NAMES,
        count=st.none() | st.integers(-(2**63), 2**63 - 1),
        share=st.none() | st.floats(allow_nan=False, allow_infinity=False, width=64),
        held=st.none() | st.booleans(),
    ),
    min_size=1,
    max_size=8,
)


def _csv(rows: list[_Row]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(_LABELS)
    for row in rows:
        writer.writerow(
            [
                row.name,
                "" if row.count is None else row.count,
                "" if row.share is None else repr(row.share),
                "" if row.held is None else str(row.held).lower(),
            ]
        )
    return out.getvalue().encode()


def _same(read: list[_Row], written: list[_Row]) -> bool:
    """Return whether *read* is *written*, a float the same float (``-0.0`` read as ``0.0`` too)."""
    return len(read) == len(written) and all(
        (a.name, a.count, a.held) == (b.name, b.count, b.held)
        and (a.share == b.share or (a.share is not None and b.share is not None and math.isclose(a.share, b.share)))
        for a, b in zip(read, written, strict=True)
    )


@_SETTINGS
@given(rows=_ROWS, order=st.permutations(range(len(_LABELS))))
def test_a_csv_named_in_any_order_reads_back_the_rows_written(rows: list[_Row], order: list[int]) -> None:
    # The same file, its columns in another order: Named reads it as the struct's.
    lines = list(csv.reader(io.StringIO(_csv(rows).decode())))
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows([line[at] for at in order] for line in lines)
    named = fr.Reader(_Row, fr.Csv(), table=fr.Header(header=fr.Named()))
    assert _same(named.rows(out.getvalue().encode()), rows)


_READERS: dict[str, Callable[[bytes], object]] = {
    "Csv": fr.Reader(_Row, fr.Csv()).rows,
}


@pytest.mark.parametrize("reader", _READERS)
@_SETTINGS
@given(rows=_ROWS)
def test_a_csv_reads_back_the_rows_written(reader: str, rows: list[_Row]) -> None:
    assert _same(_READERS[reader](_csv(rows)), rows)  # ty: ignore[invalid-argument-type] (a list of _Row)


# A number cell is a double: a whole number past 2**53 is no number cell's (Excel holds 15 digits).
_SHEET_ROWS = _ROWS.filter(lambda rows: all(row.count is None or abs(row.count) < 2**53 for row in rows))


@_SETTINGS
@given(rows=_SHEET_ROWS)
def test_a_sheet_reads_back_the_rows_written(rows: list[_Row]) -> None:
    body = workbook({"S": [_LABELS, *([row.name, row.count, row.share, row.held] for row in rows)]})
    assert _same(fr.Reader(_Row, fr.Sheet(sheet="S")).rows(body), rows)


def _damaged(body: bytes, data: st.DataObject) -> bytes:
    """Return *body* cut, a byte of it changed, or a run of other bytes spliced in, as hypothesis picks."""
    at = data.draw(st.integers(0, len(body)))
    damage = data.draw(st.sampled_from(["cut", "flip", "splice"]))
    if damage == "cut":
        return body[:at]
    if damage == "flip" and at < len(body):
        return body[:at] + bytes([body[at] ^ data.draw(st.integers(1, 255))]) + body[at + 1 :]
    return body[:at] + data.draw(st.binary(max_size=8)) + body[at:]


def _reads_or_refuses(read: Callable[[bytes], object], body: bytes) -> None:
    """Read *body*: rows or a ``ReadError``, and no other exception (a ``LayoutError`` is a reader's bug here)."""
    with contextlib.suppress(ReadError):
        read(body)


@pytest.mark.parametrize("reader", _READERS)
@_SETTINGS
@given(rows=_ROWS, data=st.data())
def test_a_damaged_csv_reads_or_raises_read_error(reader: str, rows: list[_Row], data: st.DataObject) -> None:
    _reads_or_refuses(_READERS[reader], _damaged(_csv(rows), data))


_SHEETS: dict[str, Callable[[bytes], object]] = {
    "Sheet": fr.Reader(_Row, fr.Sheet(sheet="S")).rows,
}


@pytest.mark.parametrize("reader", _SHEETS)
@_SETTINGS
@given(rows=_ROWS, data=st.data())
def test_a_damaged_workbook_reads_or_raises_read_error(reader: str, rows: list[_Row], data: st.DataObject) -> None:
    body = workbook({"S": [_LABELS, *([row.name, row.count, row.share, row.held] for row in rows)]})
    _reads_or_refuses(_SHEETS[reader], _damaged(body, data))


@pytest.mark.parametrize("reader", _SHEETS)
@_SETTINGS
@given(rows=_ROWS, data=st.data())
def test_a_workbook_with_a_damaged_part_reads_or_raises_read_error(
    reader: str, rows: list[_Row], data: st.DataObject
) -> None:
    # The zip opens; a part inside it is cut or changed, which calamine and the span scan read.
    body = workbook({"S": [_LABELS, *([row.name, row.count, row.share, row.held] for row in rows)]})
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    name = data.draw(st.sampled_from(sorted(parts)))
    parts[name] = _damaged(parts[name], data)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for part, content in parts.items():
            archive.writestr(part, content)
    _reads_or_refuses(_SHEETS[reader], out.getvalue())


class _Long(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    field: str
    value: str | None


_CUTS: dict[str, Callable[[bytes], object]] = {
    "Cut": fr.Reader(_Row, fr.Csv(), table=fr.Cut(ends="blank", header=fr.Named())).rows,
    "Cut, misquoted and found": fr.Reader(
        _Row, fr.Csv(misquoted=True), table=fr.Cut(filled=(2, 1), full_rows=True), empty=True
    ).rows,
    "Found": fr.Reader(_Row, fr.Csv(), table=fr.Found(key="name", section="# ", section_field="held")).rows,
    "Found, open and read long": fr.Reader(
        _Long, fr.Csv(), table=fr.Found(key="name", open=True), shape=fr.Long(keys=re.compile(".+"))
    ).rows,
    "Cut on a sheet": fr.Reader(
        _Row, fr.Sheet(sheet="S"), table=fr.Cut(header=fr.Headers(lacking=[(), ("held",)]))
    ).rows,
}


@pytest.mark.parametrize("reader", _CUTS)
@_SETTINGS
@given(rows=_ROWS, data=st.data())
def test_a_damaged_grid_reads_or_raises_read_error(reader: str, rows: list[_Row], data: st.DataObject) -> None:
    body = (
        _csv(rows)
        if "sheet" not in reader
        else workbook({"S": [_LABELS, *([row.name, row.count, row.share, row.held] for row in rows)]})
    )
    _reads_or_refuses(_CUTS[reader], _damaged(body, data))


class _Record(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("name")]
    count: Annotated[int | None, Label("count")]


class _Keyed(msgspec.Struct, frozen=True, gc=False):
    name: str
    year: int
    count: int | None


_ANY: dict[str, Callable[[bytes], object]] = {
    **_READERS,
    **_SHEETS,
    **_CUTS,
    "Report": fr.Reader(
        _Record,
        fr.Text(),
        table=fr.Report(
            line=re.compile(r"(?P<name>\S+) +(?P<count>\S*)"),
            header_lines=[re.compile("NAME +COUNT")],
            framing=[re.compile("-+")],
        ),
        empty=True,
    ).rows,
    "Report, keyed": fr.Reader(
        _Keyed,
        fr.Text(universal_newlines=True),
        table=fr.Report(line=re.compile(r"(?P<name>\S+) +(?P<count>.*)"), framing=[re.compile(r"NAME +(?P<year>.*)")]),
        shape=fr.Keyed(key="year"),
    ).rows,
    "Xml": fr.Reader(_Record, fr.Xml(root="t", record="r")).rows,
    "Html": fr.Reader(_Record, fr.Html()).rows,
    "HtmlRecords": fr.Reader(_Record, fr.HtmlRecords(record="tr"), empty=True).rows,
}


@pytest.mark.parametrize("reader", _ANY)
@_SETTINGS
@given(body=st.binary(max_size=200) | _TEXT.map(str.encode))
def test_bytes_of_no_format_read_or_raise_read_error(reader: str, body: bytes) -> None:
    _reads_or_refuses(_ANY[reader], body)


@pytest.mark.parametrize("reader", ["Xml", "Html", "HtmlRecords"])
@_SETTINGS
@given(names=st.lists(_NAMES, min_size=1, max_size=5), data=st.data())
def test_damaged_markup_reads_or_raises_read_error(reader: str, names: list[str], data: st.DataObject) -> None:
    escaped = [name.replace("&", "&amp;").replace("<", "&lt;") for name in names]
    if reader == "Xml":
        body = "<t>" + "".join(f"<r><name>{n}</name><count>1</count></r>" for n in escaped) + "</t>"
    elif reader == "HtmlRecords":
        body = "<table>" + "".join(f"<tr><name>{n}</name><count>1</count></tr>" for n in escaped) + "</table>"
    else:
        rows = "".join(f"<tr><td>{n}</td><td>1</td></tr>" for n in escaped)
        body = f"<table><tr><th>name</th><th>count</th></tr>{rows}</table>"
    _reads_or_refuses(_ANY[reader], _damaged(body.encode(), data))


class _Line(msgspec.Struct, frozen=True, gc=False):
    region: str | None
    name: str
    count: str | None


# A report's kinds of line, each one polars' engine reads as Python's on any line: a row, its header's two lines, and
# framing that states the region for the rows below it, rules them off or is blank; a rule is a header's line too.
_ROW = re.compile(r"(?P<name>[A-Z][a-z]*(?: [A-Z][a-z]*)*) +(?P<count>-?[0-9][0-9,]*|n\.a\.)? *")
_HEADER_LINES = (re.compile("NAME +COUNT *"), re.compile("-{3,}"))
_FRAMING = (re.compile(r"REGION (?P<region>\S+)\s*"), re.compile("PAGE [0-9]+"), re.compile("[-=]+|\\s*"))
_LAST_LINE = re.compile(r"END(?: OF (?P<region>\S+))?")
_PATTERNS = [_ROW, *_HEADER_LINES, *_FRAMING, _LAST_LINE]
# A line of each kind, rows the most; now and then a blank one (U+001C is blank to Python alone) or text of none.
_KIND_LINE = st.one_of(*(st.from_regex(pattern, fullmatch=True) for pattern in (_ROW, _ROW, _ROW, *_PATTERNS)))
_REPORT_LINE = st.one_of(
    *[_KIND_LINE] * 6,
    st.sampled_from(["", " ", "\t", "\x1c", chr(0x3000)]),
    st.text("ABab -=,.019\x1c", max_size=10),
)
# A report: lines above its header (a preamble), the header's lines or none, the lines below, and its last line.
_REPORT_LINES = st.tuples(
    st.lists(_REPORT_LINE, max_size=2),
    st.tuples(*(st.from_regex(pattern, fullmatch=True) for pattern in _HEADER_LINES)).map(list) | st.just([]),
    st.lists(_REPORT_LINE, min_size=1, max_size=12),
    st.sampled_from([["END"], ["END OF WEST"], ["END"], [], ["junk"]]),
).map(lambda parts: [line for part in parts for line in part])
_SEEN: list[tuple[int, str, dict[str, str | None]]] = []


@dataclasses.dataclass(frozen=True, kw_only=True)
class _Seen(fr.Report):
    """A report of one's own, which notes each line it is handed: its number, its kind's pattern and its groups."""

    @typing.override
    def check_lines(self, read: Sequence[tuple[int, re.Match[str]]]) -> None:
        _SEEN.extend((number, match.re.pattern, match.groupdict()) for number, match in read)
        super().check_lines(read)


def _outcome(read: Callable[[bytes], object], body: bytes) -> tuple[object, ...]:
    """Return the rows reading *body* returns, or the error it raises, and the lines a ``_Seen`` report is handed."""
    _SEEN.clear()
    try:
        return read(body), list(_SEEN)
    except ReadError as e:
        return type(e), str(e), e.row, list(_SEEN)


@_SETTINGS
@given(
    lines=_REPORT_LINES,
    blank_rows=st.sampled_from(["refuse", "drop", "keep"]),
    preamble=st.booleans(),
    empty=st.booleans(),
)
def test_polars_reads_each_line_of_a_report_as_python_does(
    lines: list[str], blank_rows: Literal["refuse", "drop", "keep"], *, preamble: bool, empty: bool
) -> None:
    # Each line's kind and groups, a blank line and one of no kind included: the rows read, or the error raised.
    assert all(found is not None and found[1] is None for found in map(_translated, _PATTERNS))
    body = "\n".join(lines).encode() + b"\n"
    for report in (fr.Report, _Seen):
        table = report(_ROW, header_lines=_HEADER_LINES, framing=_FRAMING, last_line=_LAST_LINE, preamble=preamble)
        reader = fr.Reader(_Line, fr.Text(blank_rows=blank_rows), table=table, empty=empty).rows
        polars = _outcome(reader, body)
        with mock.patch("flatread._reports._polars_lines", return_value=None):
            assert _outcome(reader, body) == polars


# A Python regex dense in what polars' engine might read otherwise: classes, escapes, braces, groups and repeats.
_ATOMS = st.sampled_from([
    *["a", "b", " ", "-", ",", ".", "^", "$", "{", "}", "]", "{}", "é", "\x1c"],
    *[r"\s", r"\S", r"\d", r"\D", r"\w", r"\W", r"\b", r"\B", r"\A", r"\Z", r"\x41", r"\\", r"\.", r"\<"],
    *["[a-c]", "[^a ]", "[]a]", "[a-]", r"[\s,]", r"[^\S]", r"[\d-]", "[[a]", "[a&&b]", "[--/]", r"[\b]"],
])  # fmt: skip
_QUANTIFIERS = st.sampled_from(["", "", "*", "+", "?", "*?", "??", "{2}", "{1,3}", "{,2}", "{2,}", "{ 1,2}", "*+"])
_REGEX = st.recursive(
    st.tuples(_ATOMS, _QUANTIFIERS).map("".join),
    lambda inner: st.one_of(
        st.tuples(st.sampled_from(["(", "(?:", "(?P<g>", "(?P<h>"]), inner, st.sampled_from(["", "?", "??", "*"])).map(
            lambda part: f"{part[0]}{part[1]}){part[2]}"
        ),
        st.lists(inner, min_size=2, max_size=4).map("".join),
        st.tuples(inner, inner).map("|".join),
    ),
    max_leaves=10,
)


@_SETTINGS
@given(regexes=st.lists(_REGEX.map("(?P<whole>{})".format), min_size=4, max_size=8), data=st.data())
def test_polars_reads_a_pattern_where_python_does_groups_and_all(regexes: list[str], data: st.DataObject) -> None:
    # A fullmatch and its groups, a search, and every match where none is of no text (then polars' engine finds apart).
    for regex in regexes:
        with warnings.catch_warnings(action="ignore", category=FutureWarning):  # [[ and && in a class: literals
            try:
                pattern = re.compile(regex)
            except re.error:  # two groups of one name, a repeat of nothing
                continue
            if (found := _translated(pattern)) is None:
                continue
            around = st.from_regex(pattern, fullmatch=True) | st.from_regex(pattern)
            lines = around | st.text("ab -,.{}]é\x1c\n", max_size=6)
            drawn = pl.Series(data.draw(st.lists(lines, min_size=4, max_size=8)), dtype=pl.String)
        written, unsafe = found
        drawn = drawn if unsafe is None else drawn.filter(~drawn.str.contains(unsafe))
        groups = drawn.str.extract_groups(_whole(written)).to_list()
        for line, hit, got in zip(drawn, drawn.str.contains(_whole(written)), groups, strict=True):
            match = pattern.fullmatch(line)
            assert hit == (match is not None), (regex, line)
            assert match is None or {name: got[name] for name in pattern.groupindex} == match.groupdict(), (regex, line)
        assert drawn.str.contains(written).to_list() == [pattern.search(line) is not None for line in drawn], regex
        if pattern.fullmatch("") is None and _ASSERTIONS.search(written) is None:
            every = [[match.group() for match in pattern.finditer(line)] for line in drawn]
            assert drawn.str.extract_all(written).to_list() == every, regex


@_SETTINGS
@given(regexes=st.lists(_REGEX.map("(?P<whole>{})".format), min_size=2, max_size=4), data=st.data())
def test_polars_finds_each_line_s_first_kind_in_one_pass_as_python_does(
    regexes: list[str], data: st.DataObject
) -> None:
    # A report's kinds in one alternation: each line's kind the first that fullmatches it, its groups that kind's own.
    with warnings.catch_warnings(action="ignore", category=FutureWarning):  # [[ and && in a class: literals
        kinds = []
        for regex in regexes:
            with contextlib.suppress(re.error):  # two groups of one name, a repeat of nothing
                kinds.append(re.compile(regex))
        if (alternation := _alternation(tuple(kinds))) is None:
            return
        of_a_kind = [st.from_regex(kind, fullmatch=True) for kind in kinds]
        drawn = st.lists(st.one_of(*of_a_kind, st.text("ab -,.]é\x1c")), min_size=4, max_size=10)
        lines = pl.Series(data.draw(drawn), dtype=pl.String)
    unsafe = [found[1] for found in map(_translated, kinds) if found is not None and found[1] is not None]
    if unsafe:  # lines whose kinds polars' engine may read otherwise are Python's
        lines = lines.filter(~pl.select(pl.any_horizontal(lines.str.contains(held) for held in unsafe)).to_series())
    for line, got in zip(lines, lines.str.extract_groups(alternation).to_list(), strict=True):
        first = next(((at, match) for at, kind in enumerate(kinds) if (match := kind.fullmatch(line))), None)
        assert [at for at in range(len(kinds)) if got[f"k{at}"] is not None] == ([] if first is None else [first[0]])
        if first is not None:
            at, match = first
            assert {name: got[f"k{at}_{number}"] for name, number in kinds[at].groupindex.items()} == match.groupdict()
