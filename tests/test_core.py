"""``flatread.core``'s typing steps: a field's scalar type, and a body's closing line ending.

And a Python regex as polars' engine fullmatches a line: by exactly where Python's does, groups and all, or not at all.
"""

import re
import warnings
from typing import Literal, NewType

import polars as pl
import pytest

from flatread._columns import _BLANK, _SPACE, _check_ending, _polars_fullmatch, _polars_lines, _scalar_type
from flatread.errors import ReadError

_Code = NewType("_Code", str)


def test_scalar_type_unwraps_none_newtype_and_literal() -> None:
    assert _scalar_type(float | None) is float
    assert _scalar_type(_Code | None) is str
    assert _scalar_type(Literal["a", "b"]) is str
    assert _scalar_type(int) is int


def test_check_ending_refuses_a_cut_body() -> None:
    _check_ending(b"a\n", final_line_ending=True)
    with pytest.raises(ReadError, match="it was cut"):
        _check_ending(b"a\n", final_line_ending=False)


def test_python_s_whitespace_is_polars_and_the_information_separators() -> None:
    chars = [chr(c) for c in range(0x110000) if not 0xD800 <= c <= 0xDFFF]
    every = pl.Series(chars, dtype=pl.String)
    assert set(every.filter(every.str.contains(rf"\A[{_SPACE}]\z"))) == set(re.findall(r"\s", "".join(chars)))
    assert set(every.filter(every.str.contains(_BLANK))) == {char for char in chars if not char.strip()}
    ascii_ = pl.Series([chr(c) for c in range(0x80)], dtype=pl.String)  # where polars' \d and \w are Python's
    for shorthand in (r"\d", r"\w"):
        assert list(ascii_.filter(ascii_.str.contains(rf"\A{shorthand}\z"))) == re.findall(shorthand, "".join(ascii_))


@pytest.mark.parametrize(
    ("pattern", "lines"),
    [
        (r"(?P<name>\S+) +(?P<n>\S*)", ["ab 1", "ab ", "a\x1cb 2", " ab 1", "é 2"]),
        (r"[^\s,]+,[\s]*[\S]", ["a, b", "a,\x1cb", "a,\x1c\x1c", "a,,"]),
        (r"(?P<x>a)?b{,2}c{2,}d{1}e{}f{ 1}", ["accde{}f{ 1}", "abbccde{}f{ 1}", "bcde{}f{ 1}"]),
        (r"[]a-c^]+[^]]\]", ["]a^b]", "]]]", "b-]"]),
        (r"[a-][\d-][-x]", ["a5x", "--x", "-5-"]),
        ("[\\x41-\\u005A\\b]\\x41\\u0042\\U00000043", ["DABC", "\bABC", "aABC"]),
        (r"[[a]&&\é\\\.\<]+", ["[a&&é\\.<", "a", "aa"]),
        (r"\Aa\b \B\w\W\d\D\Z", ["a xx-15", "a  x15"]),
        (r"a.b|^c$|\t\n\r\f\v\a", ["axb", "c", "\t\n\r\f\v\a", "a\nb"]),
        (r"(?P<y>a|b)(?:c|d)??(e)", ["ae", "bce", "ade", "e"]),
    ],
)
def test_polars_fullmatches_a_line_where_python_does_groups_and_all(pattern: str, lines: list[str]) -> None:
    with warnings.catch_warnings(action="ignore", category=FutureWarning):  # [[ and && in a class, Python's literals
        compiled = re.compile(pattern)
    found = _polars_fullmatch(compiled)
    assert found is not None
    regex, _ = found
    held = pl.Series(lines, dtype=pl.String)
    matched = [compiled.fullmatch(line) for line in lines]
    assert held.str.contains(regex).to_list() == [match is not None for match in matched]
    groups = held.str.extract_groups(regex).to_list()
    assert [
        {name: got[name] for name in compiled.groupindex} for got, match in zip(groups, matched, strict=True) if match
    ] == [match.groupdict() for match in matched if match]


@pytest.mark.parametrize(
    "pattern",
    [
        re.compile("a", re.IGNORECASE),
        re.compile("(?=a)a"),
        re.compile("(?i:a)"),
        re.compile("a*+"),
        re.compile("(?P<x>a)*"),
        re.compile("(?:(?P<x>a)b){2}"),
        re.compile(r"(a)\1"),
        re.compile(r"\0"),
        re.compile(r"\N{EM DASH}"),
        re.compile(r"[\0]"),
        re.compile(r"[\x00-\177]"),  # a range whose high end is an octal escape
        re.compile("(?P<a·b>x)"),  # a name polars' engine refuses
        re.compile("(?:a{1000}){1000}"),  # past its size
    ],
)
def test_a_pattern_polars_might_read_otherwise_is_left_to_python(pattern: re.Pattern[str]) -> None:
    assert _polars_fullmatch(pattern) is None


def test_a_line_polars_might_read_otherwise_is_left_to_python() -> None:
    ascii_, wide, broken = (pl.Series(lines, dtype=pl.String) for lines in (["a1", "b2"], ["a1", "b²"], ["a1", "b\n"]))
    shorthand, end = re.compile(r"\w\d"), re.compile("..$")
    regexes = _polars_lines([shorthand, end], ascii_)
    assert regexes is not None
    assert [ascii_.str.contains(regex).to_list() for regex in regexes] == [[True, True], [True, True]]
    assert _polars_lines([shorthand], wide) is None  # a superscript, which Python's \w reads and polars' does not
    assert _polars_lines([end], broken) is None  # a last LF, before which Python's $ matches
    assert _polars_lines([shorthand, re.compile("a", re.IGNORECASE)], ascii_) is None
